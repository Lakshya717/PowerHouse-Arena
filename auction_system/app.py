import os
import json
import pandas as pd
import re
import shutil
import urllib.parse
import urllib.request
import ipaddress
import socket
import sys
from flask import Flask, render_template, request, redirect, url_for, flash, send_from_directory, session, jsonify
from flask_sqlalchemy import SQLAlchemy
from flask_admin import Admin, AdminIndexView, expose
from flask_admin.contrib.sqla import ModelView
from werkzeug.utils import secure_filename
from flask_socketio import SocketIO, emit
from datetime import datetime
import random
from sqlalchemy import UniqueConstraint
from sqlalchemy.orm import joinedload

app = Flask(__name__)
app.secret_key = os.environ.get('AUCTION_SECRET_KEY', 'supersecretkey')
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///auction.db'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
AUCTION_ADMIN_PASSWORD = os.environ.get('AUCTION_ADMIN_PASSWORD', '').strip()

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
UPLOAD_ROOT = os.path.join(BASE_DIR, 'uploads')
UPLOAD_PHOTOS = os.path.join(UPLOAD_ROOT, 'photos')
os.makedirs(UPLOAD_ROOT, exist_ok=True)
os.makedirs(UPLOAD_PHOTOS, exist_ok=True)

app.config['UPLOAD_FOLDER'] = UPLOAD_ROOT
app.config['UPLOAD_PHOTOS_FOLDER'] = UPLOAD_PHOTOS

db = SQLAlchemy(app)
socketio = SocketIO(app, cors_allowed_origins='*', async_mode='threading')


def _clean_category(value: str) -> str:
    """Clean role/category from forms/CSV without introducing new canonical values."""
    value = (value or '').strip()
    if not value or value.lower() == 'nan':
        return ''
    return value


def _category_key(value: str) -> str:
    return re.sub(r'[^a-z0-9]', '', (value or '').lower())


def _resolve_category(value: str, *, create_if_missing: bool = False) -> str:
    """Resolve a category name via admin-defined aliases.

    If `create_if_missing=True`, unknown categories are created so CSV imports don't lose data.
    """
    value = _clean_category(value)
    if not value:
        return ''

    key = _category_key(value)
    alias = CategoryAlias.query.filter_by(alias_key=key).first()
    if alias:
        return alias.category.name

    direct = Category.query.filter_by(name_key=key).first()
    if direct:
        return direct.name

    if create_if_missing:
        created = _get_or_create_category(value)
        return created.name

    return value

# --- MODELS ---

class Season(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    status = db.Column(db.String(20), nullable=False, default='ACTIVE')  # ACTIVE | CLOSED
    started_at = db.Column(db.DateTime, default=datetime.utcnow)
    ended_at = db.Column(db.DateTime, nullable=True)
    notes = db.Column(db.String(255), nullable=True)

    def __repr__(self):
        return f'<Season {self.name} ({self.status})>'


class Team(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    acronym = db.Column(db.String(10), nullable=False) # e.g. CSK, MI
    budget = db.Column(db.Integer, default=10000)      # Total purse points
    budget_used = db.Column(db.Integer, default=0)

    # Archived teams keep history but do not participate in bidding.
    is_archived = db.Column(db.Boolean, default=False)

    season_id = db.Column(db.Integer, db.ForeignKey('season.id'), nullable=True)
    season = db.relationship('Season', backref=db.backref('teams', lazy=True))

    captain_player_id = db.Column(db.Integer, db.ForeignKey('player.id'), nullable=True)
    captain_player = db.relationship('Player', foreign_keys=[captain_player_id], post_update=True)
    photo_path = db.Column(db.String(255), nullable=True)  # e.g. photos/team.png
    
    # Relationship to access players easily (team.players)
    players = db.relationship('Player', backref='team', lazy=True, foreign_keys='Player.team_id')

    def __repr__(self):
        return f'<Team {self.acronym}>'


class Player(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    roll_no = db.Column(db.String(20), unique=True, nullable=False)
    name = db.Column(db.String(100), nullable=False)
    # Optional (some forms/CSV may omit it). Keep as string in DB for compatibility.
    mobile_no = db.Column(db.String(20), nullable=True, default='')
    category = db.Column(db.String(50), nullable=False)
    
    batting_hand = db.Column(db.String(20), nullable=True)
    bowling_hand = db.Column(db.String(20), nullable=True)
    bowling_style = db.Column(db.String(50), nullable=True)
    
    is_sold = db.Column(db.Boolean, default=False)
    sold_price = db.Column(db.Integer, default=0)

    # Captains are pre-assigned to a team and cannot be auctioned
    is_captain = db.Column(db.Boolean, default=False)

    # Auction lifecycle tag:
    # - PENDING: not auctioned yet (default)
    # - SOLD: sold in auction
    # - UNSOLD: auctioned but not sold (goes to unsold pool)
    auction_tag = db.Column(db.String(20), nullable=True, default='PENDING')

    photo_path = db.Column(db.String(255), nullable=True)  # e.g. photos/player.png

    # Past-season batting/bowling leaderboard stats (JSON text; labels embedded for display).
    performance_profile = db.Column(db.Text, nullable=True)
    
    # Foreign Key to link to Team
    team_id = db.Column(db.Integer, db.ForeignKey('team.id'), nullable=True)

    def __repr__(self):
        return f'<Player {self.name}>'


class Auction(db.Model):
    id = db.Column(db.Integer, primary_key=True)

    player_id = db.Column(db.Integer, db.ForeignKey('player.id'), nullable=False)
    player = db.relationship('Player', backref=db.backref('auctions', lazy=True))

    season_id = db.Column(db.Integer, db.ForeignKey('season.id'), nullable=True)
    season = db.relationship('Season', backref=db.backref('auctions', lazy=True))

    status = db.Column(db.String(20), default='ACTIVE')  # ACTIVE | SOLD | UNSOLD
    base_price = db.Column(db.Integer, default=0)
    current_bid = db.Column(db.Integer, default=0)
    min_increment = db.Column(db.Integer, default=50)

    leading_team_id = db.Column(db.Integer, db.ForeignKey('team.id'), nullable=True)
    leading_team = db.relationship('Team', foreign_keys=[leading_team_id])

    started_at = db.Column(db.DateTime, default=datetime.utcnow)
    ended_at = db.Column(db.DateTime, nullable=True)

    def __repr__(self):
        return f'<Auction {self.id} {self.status}>'


class Bid(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    auction_id = db.Column(db.Integer, db.ForeignKey('auction.id'), nullable=False)
    auction = db.relationship('Auction', backref=db.backref('bids', lazy=True))

    team_id = db.Column(db.Integer, db.ForeignKey('team.id'), nullable=False)
    team = db.relationship('Team')

    season_id = db.Column(db.Integer, db.ForeignKey('season.id'), nullable=True)
    season = db.relationship('Season', backref=db.backref('bids', lazy=True))

    amount = db.Column(db.Integer, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f'<Bid {self.id} {self.amount}>'


class SeasonAssignment(db.Model):
    __tablename__ = 'season_assignment'
    __table_args__ = (
        UniqueConstraint('season_id', 'player_id', name='uq_season_player_assignment'),
    )

    id = db.Column(db.Integer, primary_key=True)
    season_id = db.Column(db.Integer, db.ForeignKey('season.id'), nullable=False)
    season = db.relationship('Season', backref=db.backref('assignments', lazy=True))

    player_id = db.Column(db.Integer, db.ForeignKey('player.id'), nullable=False)
    player = db.relationship('Player', backref=db.backref('season_assignments', lazy=True))

    team_id = db.Column(db.Integer, db.ForeignKey('team.id'), nullable=False)
    team = db.relationship('Team', backref=db.backref('season_assignments', lazy=True))

    sold_price = db.Column(db.Integer, default=0)
    is_captain = db.Column(db.Boolean, default=False)
    auction_id = db.Column(db.Integer, db.ForeignKey('auction.id'), nullable=True)
    auction = db.relationship('Auction')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f'<SeasonAssignment s={self.season_id} p={self.player_id}>'


class SeasonExclusion(db.Model):
    """Marks a player as out of the auction pipeline for one season.

    Does not change Player.auction_tag / is_sold / team_id. Past SeasonAssignment
    and auction rows are preserved. New seasons start with no exclusions.
    """
    __tablename__ = 'season_exclusion'
    __table_args__ = (
        UniqueConstraint('season_id', 'player_id', name='uq_season_player_exclusion'),
    )

    id = db.Column(db.Integer, primary_key=True)
    season_id = db.Column(db.Integer, db.ForeignKey('season.id'), nullable=False)
    season = db.relationship('Season', backref=db.backref('exclusions', lazy=True))

    player_id = db.Column(db.Integer, db.ForeignKey('player.id'), nullable=False)
    player = db.relationship('Player', backref=db.backref('season_exclusions', lazy=True))

    note = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f'<SeasonExclusion s={self.season_id} p={self.player_id}>'


class SiteSettings(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    org_logo_path = db.Column(db.String(255), nullable=True)  # e.g. branding/logo.png


class Category(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), unique=True, nullable=False)
    name_key = db.Column(db.String(80), unique=True, nullable=False)

    def __repr__(self):
        return f'<Category {self.name}>'


class CategoryAlias(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    category_id = db.Column(db.Integer, db.ForeignKey('category.id'), nullable=False)
    category = db.relationship(
        'Category',
        backref=db.backref('aliases', lazy=True, cascade='all, delete-orphan'),
    )
    alias = db.Column(db.String(80), unique=True, nullable=False)
    alias_key = db.Column(db.String(80), unique=True, nullable=False)

    def __repr__(self):
        return f'<CategoryAlias {self.alias}>'


def _get_or_create_category(name: str) -> 'Category':
    name = _clean_category(name)
    if not name:
        raise ValueError('Category name required')

    key = _category_key(name)

    # If an alias already covers this, return the canonical category.
    existing_alias = CategoryAlias.query.filter_by(alias_key=key).first()
    if existing_alias:
        return existing_alias.category

    existing = Category.query.filter_by(name_key=key).first()
    if existing:
        return existing

    c = Category(name=name, name_key=key)
    db.session.add(c)
    db.session.flush()

    # Ensure the canonical name itself matches via alias lookups.
    db.session.add(CategoryAlias(category_id=c.id, alias=name, alias_key=key))
    return c


def _add_alias(category: Category, alias: str) -> None:
    alias = _clean_category(alias)
    if not alias:
        raise ValueError('Alias required')

    key = _category_key(alias)
    if CategoryAlias.query.filter_by(alias_key=key).first():
        raise ValueError('Alias already exists')

    db.session.add(CategoryAlias(category_id=category.id, alias=alias, alias_key=key))


def ensure_schema():
    """Lightweight schema upgrader for SQLite (adds missing columns)."""
    try:
        engine = db.engine
    except Exception:
        return

    def _cols(table_name: str) -> set[str]:
        with engine.connect() as conn:
            rows = conn.exec_driver_sql(f"PRAGMA table_info({table_name})").fetchall()
        return {r[1] for r in rows}

    added_auction_tag = False
    with engine.begin() as conn:
        # Ensure tables exist first
        db.create_all()

        team_cols = _cols('team')
        if 'captain_player_id' not in team_cols:
            conn.exec_driver_sql("ALTER TABLE team ADD COLUMN captain_player_id INTEGER")
        if 'photo_path' not in team_cols:
            conn.exec_driver_sql("ALTER TABLE team ADD COLUMN photo_path VARCHAR(255)")
        if 'is_archived' not in team_cols:
            conn.exec_driver_sql("ALTER TABLE team ADD COLUMN is_archived BOOLEAN DEFAULT 0")
        if 'season_id' not in team_cols:
            conn.exec_driver_sql("ALTER TABLE team ADD COLUMN season_id INTEGER")

        player_cols = _cols('player')
        if 'photo_path' not in player_cols:
            conn.exec_driver_sql("ALTER TABLE player ADD COLUMN photo_path VARCHAR(255)")
        if 'is_captain' not in player_cols:
            conn.exec_driver_sql("ALTER TABLE player ADD COLUMN is_captain BOOLEAN DEFAULT 0")
        if 'auction_tag' not in player_cols:
            conn.exec_driver_sql("ALTER TABLE player ADD COLUMN auction_tag VARCHAR(20) DEFAULT 'PENDING'")
            added_auction_tag = True
        if 'performance_profile' not in player_cols:
            conn.exec_driver_sql("ALTER TABLE player ADD COLUMN performance_profile TEXT")

        auction_cols = _cols('auction')
        if 'season_id' not in auction_cols:
            conn.exec_driver_sql("ALTER TABLE auction ADD COLUMN season_id INTEGER")

        bid_cols = _cols('bid')
        if 'season_id' not in bid_cols:
            conn.exec_driver_sql("ALTER TABLE bid ADD COLUMN season_id INTEGER")

        # Best-effort backfill (safe to run repeatedly)
        try:
            conn.exec_driver_sql("UPDATE player SET auction_tag='SOLD' WHERE is_sold=1")

            # If we just added the column, we can infer UNSOLD for legacy rows that still have the
            # default tag. On subsequent restarts, treat 'PENDING' as an explicit choice so admin
            # actions like "Reset UNSOLD" aren't undone.
            if added_auction_tag:
                pending_clause = "(auction_tag IS NULL OR auction_tag='' OR auction_tag='PENDING')"
            else:
                pending_clause = "(auction_tag IS NULL OR auction_tag='')"

            conn.exec_driver_sql(
                f"""
                UPDATE player
                SET auction_tag='UNSOLD'
                WHERE is_sold=0
                  AND {pending_clause}
                  AND EXISTS (
                      SELECT 1 FROM auction
                      WHERE auction.player_id = player.id
                        AND auction.status = 'UNSOLD'
                  )
                """
            )
        except Exception:
            pass

    _bootstrap_seasons()
    _migrate_performance_season2_label_to_season1()


def _migrate_performance_season2_label_to_season1():
    """Leaderboard CSVs are Season 1 stats; fix profiles imported as Season 2."""
    try:
        players = Player.query.filter(Player.performance_profile.isnot(None)).all()
        changed = False
        for p in players:
            data = _player_performance_payload(p.performance_profile)
            if not data:
                continue
            seasons = data.get('seasons') or []
            if not any(s.get('seasonName') == 'Season 2' for s in seasons):
                continue
            others = [s for s in seasons if s.get('seasonName') not in ('Season 1', 'Season 2')]
            migrated = []
            for s in seasons:
                if s.get('seasonName') == 'Season 2':
                    block = dict(s)
                    block['seasonName'] = 'Season 1'
                    migrated.append(block)
            if not migrated:
                continue
            p.performance_profile = json.dumps(
                {'schemaVersion': 1, 'seasons': others + migrated},
                ensure_ascii=False,
            )
            changed = True
        if changed:
            db.session.commit()
    except Exception as e:
        db.session.rollback()
        print(f'[auction] performance season migrate warning: {e}')


def _bootstrap_seasons():
    """Create/backfill a legacy season and attach existing rows once."""
    try:
        if Season.query.count() == 0:
            has_active_team = Team.query.filter(
                (Team.is_archived.is_(False)) | (Team.is_archived.is_(None))
            ).first() is not None
            season = Season(
                name='Season 1',
                status='ACTIVE' if has_active_team else 'CLOSED',
                started_at=datetime.utcnow(),
                ended_at=None if has_active_team else datetime.utcnow(),
                notes='Bootstrapped from existing auction data',
            )
            db.session.add(season)
            db.session.flush()
        else:
            season = (
                Season.query.filter_by(status='ACTIVE').order_by(Season.id.desc()).first()
                or Season.query.order_by(Season.id.asc()).first()
            )

        if not season:
            return

        # Attach unscoped rows to this season.
        Team.query.filter(Team.season_id.is_(None)).update(
            {Team.season_id: season.id}, synchronize_session=False
        )
        Auction.query.filter(Auction.season_id.is_(None)).update(
            {Auction.season_id: season.id}, synchronize_session=False
        )
        Bid.query.filter(Bid.season_id.is_(None)).update(
            {Bid.season_id: season.id}, synchronize_session=False
        )

        # Snapshot current live assignments if missing.
        assigned = Player.query.filter(Player.team_id.isnot(None)).all()
        for p in assigned:
            existing = SeasonAssignment.query.filter_by(
                season_id=season.id, player_id=p.id
            ).first()
            if existing:
                continue
            sold_auction = (
                Auction.query.filter_by(player_id=p.id, status='SOLD', season_id=season.id)
                .order_by(Auction.id.desc())
                .first()
            )
            db.session.add(SeasonAssignment(
                season_id=season.id,
                player_id=p.id,
                team_id=p.team_id,
                sold_price=int(p.sold_price or 0),
                is_captain=bool(getattr(p, 'is_captain', False)),
                auction_id=sold_auction.id if sold_auction else None,
            ))

        db.session.commit()
    except Exception as e:
        db.session.rollback()
        print(f'[auction] season bootstrap warning: {e}')


def _get_active_season() -> Season | None:
    return Season.query.filter_by(status='ACTIVE').order_by(Season.id.desc()).first()


def _require_active_season() -> Season:
    season = _get_active_season()
    if season:
        return season
    # Safety net: create an empty active season if somehow missing.
    season = Season(name=f'Season {Season.query.count() + 1}', status='ACTIVE')
    db.session.add(season)
    db.session.commit()
    return season


def _active_season_excluded_player_ids() -> set[int]:
    season = _get_active_season()
    if not season:
        return set()
    rows = SeasonExclusion.query.filter_by(season_id=season.id).with_entities(SeasonExclusion.player_id).all()
    return {r[0] for r in rows}


def _is_excluded_from_active_season(player_id: int) -> bool:
    season = _get_active_season()
    if not season:
        return False
    return (
        SeasonExclusion.query.filter_by(season_id=season.id, player_id=player_id).first()
        is not None
    )


def _exclude_player(season_id: int, player_id: int, note: str | None = None) -> SeasonExclusion:
    row = SeasonExclusion.query.filter_by(season_id=season_id, player_id=player_id).first()
    if not row:
        row = SeasonExclusion(season_id=season_id, player_id=player_id)
        db.session.add(row)
    if note is not None:
        row.note = note
    return row


def _include_player(season_id: int, player_id: int) -> bool:
    """Remove active-season exclusion. Returns True if a row was deleted."""
    row = SeasonExclusion.query.filter_by(season_id=season_id, player_id=player_id).first()
    if not row:
        return False
    db.session.delete(row)
    return True


def _upsert_season_assignment(
    *,
    season_id: int,
    player: Player,
    team_id: int,
    sold_price: int = 0,
    is_captain: bool = False,
    auction_id: int | None = None,
) -> SeasonAssignment:
    row = SeasonAssignment.query.filter_by(season_id=season_id, player_id=player.id).first()
    if not row:
        row = SeasonAssignment(season_id=season_id, player_id=player.id, team_id=team_id)
        db.session.add(row)
    row.team_id = team_id
    row.sold_price = int(sold_price or 0)
    row.is_captain = bool(is_captain)
    if auction_id is not None:
        row.auction_id = auction_id
    return row


def _close_active_season(*, new_season_name: str | None = None) -> tuple[Season, Season]:
    """Close the active season: snapshot, archive teams, reset players, open next season."""
    season = _get_active_season()
    if not season:
        raise ValueError('No active season to close')

    if _get_active_auction():
        raise ValueError('Finish or mark unsold the active auction before closing the season')

    season_teams = Team.query.filter_by(season_id=season.id).all()
    team_ids = [t.id for t in season_teams]

    # Snapshot every player currently on a team of this season.
    for team in season_teams:
        for p in Player.query.filter_by(team_id=team.id).all():
            sold_auction = (
                Auction.query.filter_by(player_id=p.id, status='SOLD', season_id=season.id)
                .order_by(Auction.id.desc())
                .first()
            )
            _upsert_season_assignment(
                season_id=season.id,
                player=p,
                team_id=team.id,
                sold_price=int(p.sold_price or 0),
                is_captain=bool(getattr(p, 'is_captain', False)),
                auction_id=sold_auction.id if sold_auction else None,
            )

    # Tag any remaining unscoped auctions/bids for this season.
    Auction.query.filter(Auction.season_id.is_(None)).update(
        {Auction.season_id: season.id}, synchronize_session=False
    )
    Bid.query.filter(Bid.season_id.is_(None)).update(
        {Bid.season_id: season.id}, synchronize_session=False
    )

    for team in season_teams:
        team.is_archived = True
        team.captain_player_id = None

    # Reset live player pool for re-draft (includes captains and sold players from this season).
    reset_q = Player.query
    if team_ids:
        reset_q = reset_q.filter(
            (Player.team_id.in_(team_ids))
            | (Player.is_sold.is_(True))
            | (Player.is_captain.is_(True))
            | (Player.auction_tag == 'SOLD')
        )
    else:
        reset_q = reset_q.filter(
            (Player.is_sold.is_(True))
            | (Player.is_captain.is_(True))
            | (Player.auction_tag == 'SOLD')
        )

    for p in reset_q.all():
        p.team_id = None
        p.is_sold = False
        p.sold_price = 0
        p.auction_tag = 'PENDING'
        p.is_captain = False

    season.status = 'CLOSED'
    season.ended_at = datetime.utcnow()

    next_name = (new_season_name or '').strip() or f'Season {Season.query.count() + 1}'
    new_season = Season(name=next_name, status='ACTIVE', started_at=datetime.utcnow())
    db.session.add(new_season)
    db.session.commit()
    return season, new_season


def _get_site_settings() -> SiteSettings:
    s = SiteSettings.query.get(1)
    if not s:
        s = SiteSettings(id=1)
        db.session.add(s)
        db.session.commit()
    return s


# --- Flask-Admin ---

def _admin_password_configured() -> bool:
    return bool(AUCTION_ADMIN_PASSWORD)


def _admin_allowed() -> bool:
    if session.get('auction_admin_ok'):
        return True
    if not _admin_password_configured():
        # Open only when no password is set (dev). Prefer setting AUCTION_ADMIN_PASSWORD live.
        return True
    return False


class SecureAdminIndexView(AdminIndexView):
    def is_accessible(self):
        return _admin_allowed()

    def inaccessible_callback(self, name, **kwargs):
        return redirect(url_for('admin_login', next=request.url))


class SecureModelView(ModelView):
    page_size = 50
    can_view_details = True

    def is_accessible(self):
        return _admin_allowed()

    def inaccessible_callback(self, name, **kwargs):
        return redirect(url_for('admin_login', next=request.url))


admin = Admin(
    app,
    name='Powerhouse Admin',
    template_mode='bootstrap4',
    index_view=SecureAdminIndexView(),
    url='/admin',
)


@app.route('/admin-auth/login', methods=['GET', 'POST'])
def admin_login():
    next_url = request.args.get('next') or request.form.get('next') or '/admin/'
    if session.get('auction_admin_ok'):
        return redirect(next_url)
    if not _admin_password_configured():
        session['auction_admin_ok'] = True
        return redirect(next_url)

    error = None
    if request.method == 'POST':
        password = request.form.get('password', '')
        if password == AUCTION_ADMIN_PASSWORD:
            session['auction_admin_ok'] = True
            return redirect(next_url)
        error = 'Incorrect password'

    return render_template('admin_login.html', error=error, next_url=next_url)


@app.route('/admin-auth/logout')
def admin_logout():
    session.pop('auction_admin_ok', None)
    flash('Admin logged out')
    return redirect(url_for('index'))


def _register_admin_views():
    admin.add_view(SecureModelView(Season, db.session, category='Seasons'))
    admin.add_view(SecureModelView(SeasonAssignment, db.session, category='Seasons'))
    admin.add_view(SecureModelView(SeasonExclusion, db.session, category='Seasons'))
    admin.add_view(SecureModelView(Team, db.session, category='Roster'))
    admin.add_view(SecureModelView(Player, db.session, category='Roster'))
    admin.add_view(SecureModelView(Auction, db.session, category='Auction'))
    admin.add_view(SecureModelView(Bid, db.session, category='Auction'))
    admin.add_view(SecureModelView(Category, db.session, category='Meta'))
    admin.add_view(SecureModelView(CategoryAlias, db.session, category='Meta'))
    admin.add_view(SecureModelView(SiteSettings, db.session, category='Meta'))


_register_admin_views()

if not AUCTION_ADMIN_PASSWORD:
    print(
        '[auction] WARNING: AUCTION_ADMIN_PASSWORD is not set — /admin is open. '
        'Set AUCTION_ADMIN_PASSWORD for live events.'
    )

def _save_org_logo(file_storage):
    if not file_storage or not getattr(file_storage, 'filename', ''):
        return None
    filename = secure_filename(file_storage.filename)
    if not filename:
        return None

    stamp = datetime.utcnow().strftime('%Y%m%d%H%M%S%f')
    name, ext = os.path.splitext(filename)
    final = f"{name}_{stamp}{ext}".lower()
    rel_path = os.path.join('branding', final).replace('\\', '/')
    abs_path = os.path.join(app.config['UPLOAD_FOLDER'], rel_path)
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    file_storage.save(abs_path)
    return rel_path


def _save_optional_photo(file_storage):
    if not file_storage or not getattr(file_storage, 'filename', ''):
        return None
    filename = secure_filename(file_storage.filename)
    if not filename:
        return None

    def _convert_to_jpg(src_abs: str, dest_abs: str) -> bool:
        try:
            from PIL import Image
            try:
                from pillow_heif import register_heif_opener
                register_heif_opener()
            except Exception:
                pass

            with Image.open(src_abs) as im:
                if getattr(im, 'mode', None) not in ('RGB', 'L'):
                    im = im.convert('RGB')
                elif im.mode == 'L':
                    im = im.convert('RGB')
                im.save(dest_abs, format='JPEG', quality=92, optimize=True)
            return True
        except Exception:
            return False

    stamp = datetime.utcnow().strftime('%Y%m%d%H%M%S%f')
    name, ext = os.path.splitext(filename)
    ext = (ext or '').lower()

    convertible_exts = {'.heic', '.heif', '.tif', '.tiff', '.bmp'}
    web_exts = {'.jpg', '.jpeg', '.png', '.gif', '.webp'}

    # If the upload is in a format browsers typically can't render (HEIC/HEIF/etc), convert to .jpg.
    if ext in convertible_exts or (ext and ext not in web_exts):
        tmp = f"{name}_{stamp}{ext or '.img'}".lower()
        tmp_rel = os.path.join('photos', tmp).replace('\\', '/')
        tmp_abs = os.path.join(app.config['UPLOAD_FOLDER'], tmp_rel)
        os.makedirs(os.path.dirname(tmp_abs), exist_ok=True)
        try:
            file_storage.save(tmp_abs)
        except Exception:
            return None

        final = f"{name}_{stamp}.jpg".lower()
        rel_path = os.path.join('photos', final).replace('\\', '/')
        abs_path = os.path.join(app.config['UPLOAD_FOLDER'], rel_path)
        ok = _convert_to_jpg(tmp_abs, abs_path)
        try:
            os.remove(tmp_abs)
        except Exception:
            pass
        return rel_path if ok else None

    final = f"{name}_{stamp}{ext}".lower()
    rel_path = os.path.join('photos', final).replace('\\', '/')
    abs_path = os.path.join(app.config['UPLOAD_FOLDER'], rel_path)
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    file_storage.save(abs_path)
    return rel_path


def _is_public_host(hostname: str) -> bool:
    """Best-effort SSRF guard: block localhost/private/link-local hosts."""
    try:
        infos = socket.getaddrinfo(hostname, None)
    except Exception:
        return False

    ips: set[str] = set()
    for info in infos:
        addr = info[4][0]
        if addr:
            ips.add(addr)

    if not ips:
        return False

    for ip_str in ips:
        try:
            ip = ipaddress.ip_address(ip_str)
        except Exception:
            return False
        if (
            ip.is_loopback
            or ip.is_private
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return False
    return True


def _guess_image_ext_from_bytes(prefix: bytes) -> str | None:
    if not prefix:
        return None
    # JPEG
    if prefix.startswith(b"\xff\xd8\xff"):
        return '.jpg'
    # PNG
    if prefix.startswith(b"\x89PNG\r\n\x1a\n"):
        return '.png'
    # GIF
    if prefix.startswith(b"GIF87a") or prefix.startswith(b"GIF89a"):
        return '.gif'
    # WebP (RIFF....WEBP)
    if len(prefix) >= 12 and prefix[0:4] == b"RIFF" and prefix[8:12] == b"WEBP":
        return '.webp'
    # HEIC/HEIF (ISO BMFF): bytes 4-8 = 'ftyp', 8-12 = brand like 'heic'
    if len(prefix) >= 12 and prefix[4:8] == b'ftyp' and prefix[8:12] in (b'heic', b'heif', b'heix', b'hevc', b'mif1'):
        return '.heic'
    return None


def _extract_drive_file_id(url: str) -> str | None:
    """Extract Google Drive file id from common share URL formats."""
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return None
    host = (parsed.hostname or '').lower()
    if 'drive.google.com' not in host:
        return None

    qs = urllib.parse.parse_qs(parsed.query or '')
    if 'id' in qs and qs['id']:
        return qs['id'][0]

    # /file/d/<id>/view
    m = re.search(r"/file/d/([^/]+)", parsed.path or '')
    if m:
        return m.group(1)
    return None


def _import_photo_from_ref(photo_ref: str | None):
    """Import a photo referenced in CSV into uploads/photos.

    Supports:
    - Local path (relative to project BASE_DIR, or absolute under BASE_DIR)
    - Public http/https URL (downloaded)
    """
    if not photo_ref:
        return None
    ref = str(photo_ref).strip().strip('"').strip("'")
    if not ref or ref.lower() == 'nan':
        return None

    lower = ref.lower()
    is_url = lower.startswith('http://') or lower.startswith('https://')

    def _finalize_copy(src_path: str, preferred_name: str | None = None):
        _, ext = os.path.splitext(src_path)
        if not ext:
            return None
        stamp = datetime.utcnow().strftime('%Y%m%d%H%M%S%f')
        safe_base = secure_filename(preferred_name or os.path.splitext(os.path.basename(src_path))[0]) or 'player'
        final = f"{safe_base}_{stamp}{ext}".lower()
        dest_abs = os.path.join(app.config['UPLOAD_PHOTOS_FOLDER'], final)
        os.makedirs(os.path.dirname(dest_abs), exist_ok=True)
        ext = ext.lower()
        try:
            shutil.copyfile(src_path, dest_abs)
        except Exception:
            return None

        if ext in ('.heic', '.heif', '.tif', '.tiff', '.bmp'):
            # Convert to jpg for browser display
            jpg_name = f"{safe_base}_{stamp}.jpg".lower()
            jpg_abs = os.path.join(app.config['UPLOAD_PHOTOS_FOLDER'], jpg_name)
            try:
                from PIL import Image
                try:
                    from pillow_heif import register_heif_opener
                    register_heif_opener()
                except Exception:
                    pass
                with Image.open(dest_abs) as im:
                    im = im.convert('RGB')
                    im.save(jpg_abs, format='JPEG', quality=92, optimize=True)
                try:
                    os.remove(dest_abs)
                except Exception:
                    pass
                return os.path.join('photos', jpg_name).replace('\\', '/')
            except Exception:
                try:
                    os.remove(dest_abs)
                except Exception:
                    pass
                return None

        return os.path.join('photos', final).replace('\\', '/')

    def _finalize_bytes(data: bytes, ext: str, preferred_name: str | None = None):
        if not ext.startswith('.'):
            ext = '.' + ext
        stamp = datetime.utcnow().strftime('%Y%m%d%H%M%S%f')
        safe_base = secure_filename(preferred_name or 'player') or 'player'
        final = f"{safe_base}_{stamp}{ext}".lower()
        dest_abs = os.path.join(app.config['UPLOAD_PHOTOS_FOLDER'], final)
        os.makedirs(os.path.dirname(dest_abs), exist_ok=True)
        try:
            with open(dest_abs, 'wb') as f:
                f.write(data)
        except Exception:
            return None
        return os.path.join('photos', final).replace('\\', '/')

    if is_url:
        # Special-case Google Drive share links: convert to direct download.
        drive_id = _extract_drive_file_id(ref)
        if drive_id:
            ref = f"https://drive.google.com/uc?export=download&id={urllib.parse.quote(drive_id)}"

        try:
            parsed = urllib.parse.urlparse(ref)
        except Exception:
            return None
        if parsed.scheme not in ('http', 'https'):
            return None
        if not parsed.netloc:
            return None

        hostname = parsed.hostname
        if not hostname or not _is_public_host(hostname):
            return None

        # Determine extension from URL path or content-type / content-disposition.
        path_ext = os.path.splitext(parsed.path)[1].lower()
        name_guess = os.path.splitext(os.path.basename(parsed.path))[0] or 'player'

        req = urllib.request.Request(
            ref,
            headers={
                'User-Agent': 'PowerHouseArena/1.0',
                'Accept': 'image/*',
            },
        )

        # Download policy: configurable max size. Set PHOTO_DOWNLOAD_MAX_MB=0 to disable.
        max_mb_raw = 0
        try:
            max_mb = int(max_mb_raw) if max_mb_raw else 50
        except Exception:
            max_mb = 50
        max_bytes = None if max_mb <= 0 else (max_mb * 1024 * 1024)

        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                ctype = (resp.headers.get('Content-Type') or '').split(';')[0].strip().lower()
                # Drive and some CDNs often return octet-stream; allow it.
                if ctype and (not ctype.startswith('image/')) and ctype != 'application/octet-stream':
                    return None

                cd = resp.headers.get('Content-Disposition') or ''
                filename = None
                m = re.search(r'filename\*=UTF-8\'\'([^;]+)', cd)
                if m:
                    filename = urllib.parse.unquote(m.group(1))
                else:
                    m = re.search(r'filename="?([^";]+)"?', cd)
                    if m:
                        filename = m.group(1)
                if filename:
                    name_guess = os.path.splitext(os.path.basename(filename))[0] or name_guess
                    if not path_ext:
                        path_ext = os.path.splitext(filename)[1].lower()

                # Stream to disk (avoid holding whole file in RAM)
                stamp = datetime.utcnow().strftime('%Y%m%d%H%M%S%f')
                safe_base = secure_filename(name_guess) or 'player'
                tmp_name = f"{safe_base}_{stamp}.download"
                tmp_abs = os.path.join(app.config['UPLOAD_PHOTOS_FOLDER'], tmp_name)
                os.makedirs(os.path.dirname(tmp_abs), exist_ok=True)

                expected_len = None
                try:
                    expected_len = int(resp.headers.get('Content-Length') or 0) or None
                except Exception:
                    expected_len = None

                total = 0
                first = b''
                with open(tmp_abs, 'wb') as f:
                    while True:
                        chunk = resp.read(128 * 1024)
                        if not chunk:
                            break
                        if not first:
                            first = chunk[:32]
                        total += len(chunk)
                        if max_bytes is not None and total > max_bytes:
                            try:
                                f.close()
                            finally:
                                try:
                                    os.remove(tmp_abs)
                                except Exception:
                                    pass
                            return None
                        f.write(chunk)

                # If server told us the size but the stream ended early, discard.
                if expected_len is not None and total < expected_len:
                    try:
                        os.remove(tmp_abs)
                    except Exception:
                        pass
                    return None

                if total <= 0:
                    try:
                        os.remove(tmp_abs)
                    except Exception:
                        pass
                    return None

        except Exception:
            return None

        # Choose extension
        ext = None
        if path_ext in ('.jpg', '.jpeg', '.png', '.webp', '.gif', '.heic', '.heif', '.tif', '.tiff', '.bmp'):
            ext = '.jpg' if path_ext == '.jpeg' else path_ext
        else:
            mapping = {
                'image/jpeg': '.jpg',
                'image/jpg': '.jpg',
                'image/png': '.png',
                'image/webp': '.webp',
                'image/gif': '.gif',
                'image/heic': '.heic',
                'image/heif': '.heif',
                'image/tiff': '.tiff',
                'image/bmp': '.bmp',
            }
            ext = mapping.get(ctype)

        if not ext:
            ext = _guess_image_ext_from_bytes(first)

        if not ext:
            try:
                os.remove(tmp_abs)
            except Exception:
                pass
            return None

        safe_base = (secure_filename(name_guess) or 'player')
        final_name = f"{safe_base}_{stamp}{ext}".lower()
        final_abs = os.path.join(app.config['UPLOAD_PHOTOS_FOLDER'], final_name)
        try:
            os.replace(tmp_abs, final_abs)
        except Exception:
            try:
                os.remove(tmp_abs)
            except Exception:
                pass
            return None

        # Convert formats browsers typically can't display.
        if ext in ('.heic', '.heif', '.tif', '.tiff', '.bmp'):
            jpg_name = f"{safe_base}_{stamp}.jpg".lower()
            jpg_abs = os.path.join(app.config['UPLOAD_PHOTOS_FOLDER'], jpg_name)
            try:
                from PIL import Image
                try:
                    from pillow_heif import register_heif_opener
                    register_heif_opener()
                except Exception:
                    pass
                with Image.open(final_abs) as im:
                    im = im.convert('RGB')
                    im.save(jpg_abs, format='JPEG', quality=92, optimize=True)
                try:
                    os.remove(final_abs)
                except Exception:
                    pass
                return os.path.join('photos', jpg_name).replace('\\', '/')
            except Exception:
                try:
                    os.remove(final_abs)
                except Exception:
                    pass
                return None

        return os.path.join('photos', final_name).replace('\\', '/')

    # Local file reference: normalize separators and remove leading ./ or .\\
    ref = ref.replace('\\', '/')
    if ref.startswith('./'):
        ref = ref[2:]
    if ref.startswith('.\\'):
        ref = ref[2:]
    ref = ref.lstrip('/')

    # Resolve to absolute path
    if os.path.isabs(ref):
        src_abs = os.path.abspath(ref)
    else:
        src_abs = os.path.abspath(os.path.join(BASE_DIR, ref))

    # Ensure within project dir
    try:
        if os.path.commonpath([src_abs, BASE_DIR]) != BASE_DIR:
            return None
    except Exception:
        return None

    if not os.path.isfile(src_abs):
        return None
    return _finalize_copy(src_abs)


def _get_active_auction():
    return Auction.query.filter_by(status='ACTIVE').order_by(Auction.id.desc()).first()


def _eligible_players_query(category: str | None = None, pool: str | None = None):
    q = Player.query.filter_by(is_sold=False, team_id=None)
    # Captains cannot be auctioned
    q = q.filter((Player.is_captain.is_(False)) | (Player.is_captain.is_(None)))

    excluded_ids = _active_season_excluded_player_ids()
    if excluded_ids:
        q = q.filter(~Player.id.in_(excluded_ids))

    if pool == 'PENDING':
        q = q.filter((Player.auction_tag == 'PENDING') | (Player.auction_tag.is_(None)) | (Player.auction_tag == ''))
    elif pool == 'UNSOLD':
        q = q.filter(Player.auction_tag == 'UNSOLD')

    if category:
        q = q.filter(Player.category == category)
    return q


def _pick_next_player_for_auction(category: str | None = None) -> tuple[Player | None, str | None]:
    """Pick the next player respecting the required order: PENDING first, then UNSOLD."""
    pending = _eligible_players_query(category, pool='PENDING').all()
    if pending:
        return random.choice(pending), 'PENDING'

    unsold = _eligible_players_query(category, pool='UNSOLD').all()
    if unsold:
        return random.choice(unsold), 'UNSOLD'

    return None, None


def _player_list_item(p: Player) -> dict:
    return {
        'id': p.id,
        'name': p.name,
        'rollNo': p.roll_no,
        'category': p.category,
    }


def _eligible_players_payload(category: str | None = None) -> dict:
    pending = (
        _eligible_players_query(category, pool='PENDING')
        .order_by(Player.name.asc())
        .all()
    )
    unsold = (
        _eligible_players_query(category, pool='UNSOLD')
        .order_by(Player.name.asc())
        .all()
    )
    return {
        'pending': [_player_list_item(p) for p in pending],
        'unsold': [_player_list_item(p) for p in unsold],
    }


def _finalize_auction_as_unsold(auction: Auction) -> None:
    auction.status = 'UNSOLD'
    auction.ended_at = datetime.utcnow()
    try:
        if auction.player and not getattr(auction.player, 'is_sold', False):
            auction.player.auction_tag = 'UNSOLD'
    except Exception:
        pass


def _photo_url(rel_path: str | None):
    if not rel_path:
        return None
    return url_for('uploaded_file', filename=rel_path)


# --- Performance profile (past-season batting/bowling leaderboards) ---

_BATTING_FIELD_LABELS = {
    'Rank': 'Rank',
    'Mat': 'Matches',
    'Inns': 'Innings',
    'Runs': 'Runs',
    'Balls': 'Balls',
    'Highest': 'Highest',
    'N/O': 'Not Outs',
    'Avg': 'Average',
    'SR': 'Strike Rate',
    '4s': 'Fours',
    '6s': 'Sixes',
    '50s': 'Fifties',
    '100s': 'Hundreds',
}

_BOWLING_FIELD_LABELS = {
    'Rank': 'Rank',
    'Mat': 'Matches',
    'Inns': 'Innings',
    'Overs': 'Overs',
    'Runs': 'Runs',
    'Wickets': 'Wickets',
    'Highest': 'Best',
    'Maidens': 'Maidens',
    'Avg': 'Average',
    'Econ': 'Economy',
    'SR': 'Strike Rate',
}

_PERFORMANCE_SUMMARY_BAT = ('Runs', 'Average', 'Strike Rate', 'Highest')
_PERFORMANCE_SUMMARY_BOWL = ('Wickets', 'Economy', 'Average', 'Best')


def _normalize_player_name(s: str | None) -> str:
    """Case/whitespace/punctuation-insensitive key for matching leaderboard names."""
    if not s:
        return ''
    text = str(s).strip().lower()
    text = re.sub(r'[^a-z0-9]+', ' ', text)
    return re.sub(r'\s+', ' ', text).strip()


def _csv_cell(value) -> str:
    if value is None:
        return ''
    try:
        if pd.isna(value):
            return ''
    except Exception:
        pass
    text = str(value).strip()
    if text.lower() == 'nan':
        return ''
    return text


def _csv_row_to_fields(row: dict, column_map: dict[str, str]) -> list[dict]:
    """Build display-ready {label, value} list from a CSV row dict."""
    fields = []
    for col, label in column_map.items():
        if col not in row:
            continue
        val = _csv_cell(row.get(col))
        if val == '':
            continue
        fields.append({'label': label, 'value': val})
    return fields


def _player_performance_payload(profile_raw) -> dict | None:
    """Parse/validate performance_profile JSON; return None if empty/invalid."""
    if not profile_raw:
        return None
    if isinstance(profile_raw, dict):
        data = profile_raw
    else:
        try:
            data = json.loads(profile_raw)
        except Exception:
            return None
    if not isinstance(data, dict):
        return None
    seasons = data.get('seasons')
    if not isinstance(seasons, list):
        return None
    cleaned = []
    for s in seasons:
        if not isinstance(s, dict):
            continue
        name = (s.get('seasonName') or '').strip()
        if not name:
            continue
        entry = {
            'seasonName': name,
            'teamName': (s.get('teamName') or '').strip() or None,
            'source': s.get('source') if isinstance(s.get('source'), dict) else {},
        }
        for key in ('batting', 'bowling'):
            block = s.get(key)
            if not isinstance(block, dict):
                continue
            fields = block.get('fields')
            if not isinstance(fields, list) or not fields:
                continue
            entry[key] = {
                'title': block.get('title') or key.title(),
                'fields': [
                    {'label': str(f.get('label') or ''), 'value': str(f.get('value') or '')}
                    for f in fields
                    if isinstance(f, dict) and (f.get('label') or f.get('value'))
                ],
            }
        if 'batting' in entry or 'bowling' in entry:
            cleaned.append(entry)
    if not cleaned:
        return None
    return {
        'schemaVersion': int(data.get('schemaVersion') or 1),
        'seasons': cleaned,
    }


def _merge_performance_season(
    player: 'Player',
    season_name: str,
    *,
    batting_fields: list[dict] | None = None,
    bowling_fields: list[dict] | None = None,
    team_name: str | None = None,
    source: dict | None = None,
) -> None:
    """Upsert one season block into player.performance_profile (leaves other seasons intact)."""
    season_name = (season_name or '').strip()
    if not season_name:
        raise ValueError('season_name required')

    existing = _player_performance_payload(getattr(player, 'performance_profile', None)) or {
        'schemaVersion': 1,
        'seasons': [],
    }
    seasons = list(existing.get('seasons') or [])
    idx = next((i for i, s in enumerate(seasons) if s.get('seasonName') == season_name), None)
    prev = seasons[idx] if idx is not None else {}

    entry = {
        'seasonName': season_name,
        'teamName': (team_name or prev.get('teamName') or None),
        'source': {**(prev.get('source') or {}), **(source or {})},
    }
    if batting_fields is not None:
        if batting_fields:
            entry['batting'] = {'title': 'Batting', 'fields': batting_fields}
    elif prev.get('batting'):
        entry['batting'] = prev['batting']

    if bowling_fields is not None:
        if bowling_fields:
            entry['bowling'] = {'title': 'Bowling', 'fields': bowling_fields}
    elif prev.get('bowling'):
        entry['bowling'] = prev['bowling']

    if idx is None:
        seasons.append(entry)
    else:
        seasons[idx] = entry

    player.performance_profile = json.dumps(
        {'schemaVersion': 1, 'seasons': seasons},
        ensure_ascii=False,
    )


def _field_value(fields: list[dict] | None, label: str) -> str | None:
    if not fields:
        return None
    for f in fields:
        if f.get('label') == label:
            v = (f.get('value') or '').strip()
            return v or None
    return None


def _performance_summary(profile: dict | None) -> dict | None:
    """Compact highlight chips for live/admin auction UI (latest season)."""
    if not profile or not profile.get('seasons'):
        return None
    latest = profile['seasons'][-1]
    highlights: list[dict] = []
    bat = (latest.get('batting') or {}).get('fields')
    bowl = (latest.get('bowling') or {}).get('fields')
    for label in _PERFORMANCE_SUMMARY_BAT:
        v = _field_value(bat, label)
        if v is not None:
            highlights.append({'label': label, 'value': v})
    for label in _PERFORMANCE_SUMMARY_BOWL:
        v = _field_value(bowl, label)
        if v is not None:
            highlights.append({'label': label, 'value': v})
    # Cap to ~6 chips
    highlights = highlights[:6]
    if not highlights:
        return None
    return {
        'seasonName': latest.get('seasonName'),
        'teamName': latest.get('teamName'),
        'highlights': highlights,
    }


def _player_auction_history(player: 'Player') -> list[dict]:
    assignments = (
        SeasonAssignment.query
        .filter_by(player_id=player.id)
        .options(
            joinedload(SeasonAssignment.season),
            joinedload(SeasonAssignment.team),
            joinedload(SeasonAssignment.auction),
        )
        .order_by(SeasonAssignment.season_id.desc())
        .all()
    )
    return [
        {
            'seasonId': a.season_id,
            'seasonName': a.season.name if a.season else None,
            'seasonStatus': a.season.status if a.season else None,
            'teamId': a.team_id,
            'teamName': a.team.name if a.team else None,
            'teamAcronym': a.team.acronym if a.team else None,
            'soldPrice': int(a.sold_price or 0),
            'isCaptain': bool(a.is_captain),
            'auctionId': a.auction_id,
            'auctionStatus': a.auction.status if a.auction else None,
        }
        for a in assignments
    ]


def _player_detail_dict(player: 'Player') -> dict:
    performance = _player_performance_payload(getattr(player, 'performance_profile', None))
    return {
        'player': {
            'id': player.id,
            'name': player.name,
            'rollNo': player.roll_no,
            'category': player.category,
            'mobileNo': player.mobile_no or '',
            'battingHand': player.batting_hand or '',
            'bowlingHand': player.bowling_hand or '',
            'bowlingStyle': player.bowling_style or '',
            'isCaptain': bool(getattr(player, 'is_captain', False)),
            'isSold': bool(player.is_sold),
            'soldPrice': int(player.sold_price or 0),
            'auctionTag': (getattr(player, 'auction_tag', None) or 'PENDING'),
            'photoUrl': _photo_url(player.photo_path),
            'teamId': player.team_id,
            'teamAcronym': player.team.acronym if player.team else None,
            'teamName': player.team.name if player.team else None,
        },
        'performance': performance,
        'performanceSummary': _performance_summary(performance),
        'history': _player_auction_history(player),
    }


def import_leaderboard_stats(
    batting_path: str | None,
    bowling_path: str | None,
    *,
    season_name: str = 'Season 1',
    batting_filename: str | None = None,
    bowling_filename: str | None = None,
) -> dict:
    """Import batting/bowling leaderboard CSVs into Player.performance_profile by normalized name.

    Returns a summary dict with matched / unmatched counts and name lists.
    """
    season_name = (season_name or '').strip() or 'Season 1'
    batting_by_name: dict[str, dict] = {}
    bowling_by_name: dict[str, dict] = {}

    def _load(path: str | None) -> list[dict]:
        if not path:
            return []
        df = pd.read_csv(path)
        df.columns = [str(c).strip() for c in df.columns]
        return df.to_dict(orient='records')

    for row in _load(batting_path):
        key = _normalize_player_name(row.get('Player Name'))
        if key:
            batting_by_name[key] = row
    for row in _load(bowling_path):
        key = _normalize_player_name(row.get('Player Name'))
        if key:
            bowling_by_name[key] = row

    all_csv_keys = set(batting_by_name) | set(bowling_by_name)
    players = Player.query.all()
    players_by_key: dict[str, list[Player]] = {}
    for p in players:
        key = _normalize_player_name(p.name)
        if key:
            players_by_key.setdefault(key, []).append(p)

    matched = 0
    ambiguous: list[str] = []
    unmatched_csv: list[str] = []
    updated_player_ids: list[int] = []

    for key in sorted(all_csv_keys):
        bat_row = batting_by_name.get(key)
        bowl_row = bowling_by_name.get(key)
        display_name = _csv_cell((bat_row or bowl_row or {}).get('Player Name')) or key
        matches = players_by_key.get(key) or []
        if not matches:
            unmatched_csv.append(display_name)
            continue
        if len(matches) > 1:
            ambiguous.append(display_name)
            # Still update the first match; report ambiguity.
        player = matches[0]

        batting_fields = (
            _csv_row_to_fields(bat_row, _BATTING_FIELD_LABELS) if bat_row else None
        )
        bowling_fields = (
            _csv_row_to_fields(bowl_row, _BOWLING_FIELD_LABELS) if bowl_row else None
        )
        team_name = _csv_cell(
            (bat_row or {}).get('Team Name') or (bowl_row or {}).get('Team Name')
        ) or None

        # Fill empty handedness / style from CSV without overwriting admin edits.
        if bat_row:
            bat_hand_raw = _csv_cell(bat_row.get('Batting Hand'))
            if bat_hand_raw and not (player.batting_hand or '').strip():
                upper = bat_hand_raw.upper()
                if 'L' in upper:
                    player.batting_hand = 'Left'
                elif 'R' in upper:
                    player.batting_hand = 'Right'
        if bowl_row:
            style = _csv_cell(bowl_row.get('Bowling Style'))
            if style and style != '-' and not (player.bowling_style or '').strip():
                player.bowling_style = style

        _merge_performance_season(
            player,
            season_name,
            batting_fields=batting_fields,
            bowling_fields=bowling_fields,
            team_name=team_name,
            source={
                k: v
                for k, v in {
                    'battingFile': batting_filename or (os.path.basename(batting_path) if batting_path else None),
                    'bowlingFile': bowling_filename or (os.path.basename(bowling_path) if bowling_path else None),
                }.items()
                if v
            },
        )
        matched += 1
        updated_player_ids.append(player.id)

    matched_keys = {k for k in all_csv_keys if players_by_key.get(k)}
    db_without = [
        p.name
        for p in players
        if _normalize_player_name(p.name) and _normalize_player_name(p.name) not in matched_keys
    ]

    db.session.commit()
    return {
        'seasonName': season_name,
        'matched': matched,
        'unmatchedCsv': unmatched_csv,
        'ambiguous': ambiguous,
        'dbWithoutStats': sorted(db_without),
        'updatedPlayerIds': updated_player_ids,
        'csvNames': len(all_csv_keys),
    }


def _teams_payload():
    # Live bidding / big screen: active-season, non-archived teams only.
    q = Team.query.filter((Team.is_archived.is_(False)) | (Team.is_archived.is_(None)))
    active = _get_active_season()
    if active:
        q = q.filter(Team.season_id == active.id)
    teams = q.order_by(Team.name.asc()).all()
    payload = []
    for t in teams:
        roster = (
            Player.query.filter_by(team_id=t.id)
            .order_by(Player.is_captain.desc(), Player.is_sold.desc(), Player.name.asc())
            .all()
        )

        payload.append({
            'id': t.id,
            'name': t.name,
            'acronym': t.acronym,
            'budget': t.budget,
            'budgetUsed': t.budget_used,
            'remaining': t.budget - t.budget_used,
            'isArchived': bool(getattr(t, 'is_archived', False)),
            'seasonId': t.season_id,
            'photoUrl': _photo_url(t.photo_path),
            'captain': {
                'id': t.captain_player.id,
                'name': t.captain_player.name,
                'rollNo': t.captain_player.roll_no,
            } if t.captain_player else None,
            'players': [
                {
                    'id': p.id,
                    'name': p.name,
                    'rollNo': p.roll_no,
                    'category': p.category,
                    'isCaptain': bool(getattr(p, 'is_captain', False)),
                    'isSold': bool(p.is_sold),
                    'soldPrice': p.sold_price,
                    'auctionTag': (getattr(p, 'auction_tag', None) or 'PENDING'),
                    'battingHand': p.batting_hand or '',
                    'bowlingHand': p.bowling_hand or '',
                    'photoUrl': _photo_url(p.photo_path),
                    'hasPerformance': bool((getattr(p, 'performance_profile', None) or '').strip()),
                } for p in roster
            ],
        })
    return payload


def _categories_payload():
    cats: set[str] = set()

    try:
        for c in Category.query.order_by(Category.name.asc()).all():
            if c.name:
                cats.add(c.name)
    except Exception:
        pass

    rows = db.session.query(Player.category).distinct().all()
    for (val,) in rows:
        v = (val or '').strip()
        if v:
            cats.add(v)

    return sorted(cats)


def _auction_payload(auction: Auction | None):
    pending_count = _eligible_players_query(pool='PENDING').count()
    unsold_count = _eligible_players_query(pool='UNSOLD').count()
    eligible = _eligible_players_payload()
    unsold_queue = eligible['unsold'][:50]
    active_season = _get_active_season()

    base = {
        'teams': _teams_payload(),
        'categories': _categories_payload(),
        'pools': {
            'pending': pending_count,
            'unsold': unsold_count,
        },
        'eligiblePlayers': eligible,
        'unsoldQueue': unsold_queue,
        'season': {
            'id': active_season.id,
            'name': active_season.name,
            'status': active_season.status,
        } if active_season else None,
    }

    if not auction:
        return {
            'hasActiveAuction': False,
            'auction': None,
            **base,
        }

    player = auction.player
    leading_team = auction.leading_team
    bid_count = Bid.query.filter_by(auction_id=auction.id).count()
    bids = (
        Bid.query.filter_by(auction_id=auction.id)
        .order_by(Bid.created_at.desc(), Bid.id.desc())
        .limit(60)
        .all()
    )
    bids.reverse()
    player_perf = _player_performance_payload(getattr(player, 'performance_profile', None))
    return {
        'hasActiveAuction': True,
        'auction': {
            'id': auction.id,
            'status': auction.status,
            'basePrice': auction.base_price,
            'currentBid': auction.current_bid,
            'minIncrement': auction.min_increment,
            'leadingTeam': {
                'id': leading_team.id,
                'name': leading_team.name,
                'acronym': leading_team.acronym,
            } if leading_team else None,
            'player': {
                'id': player.id,
                'name': player.name,
                'rollNo': player.roll_no,
                'category': player.category,
                'auctionTag': (getattr(player, 'auction_tag', None) or 'PENDING'),
                'battingHand': player.batting_hand or '',
                'bowlingHand': player.bowling_hand or '',
                'bowlingStyle': player.bowling_style,
                'photoUrl': _photo_url(player.photo_path),
                'hasPerformance': bool(player_perf),
                'performanceSummary': _performance_summary(player_perf),
            },
            'bids': [
                {
                    'id': b.id,
                    'teamId': b.team_id,
                    'teamAcronym': b.team.acronym,
                    'teamName': b.team.name,
                    'amount': b.amount,
                    'at': b.created_at.isoformat() + 'Z',
                } for b in bids
            ],
            'bidCount': bid_count,
        },
        **base,
    }


def _recompute_active_auction_from_bids(auction: Auction):
    """Recompute current_bid/leading_team from the last bid (or base price if none)."""
    last_bid = (
        Bid.query.filter_by(auction_id=auction.id)
        .order_by(Bid.created_at.desc(), Bid.id.desc())
        .first()
    )
    if not last_bid:
        auction.current_bid = auction.base_price
        auction.leading_team_id = None
        return

    auction.current_bid = last_bid.amount
    auction.leading_team_id = last_bid.team_id

# --- ROUTES ---

@app.route('/')
def index():
    tab = request.args.get('tab', 'players')
    settings = _get_site_settings()
    active_season = _get_active_season()
    # Main dashboard shows only active-season, non-archived teams.
    q = Team.query.filter((Team.is_archived.is_(False)) | (Team.is_archived.is_(None)))
    if active_season:
        q = q.filter(Team.season_id == active_season.id)
    teams = q.order_by(Team.name.asc()).all()
    players = Player.query.order_by(Player.name.asc()).all()
    excluded_player_ids = _active_season_excluded_player_ids()

    captain_ids = {t.captain_player_id for t in teams if t.captain_player_id}
    unsold_players_query = Player.query.filter_by(is_sold=False, team_id=None)
    if captain_ids:
        unsold_players_query = unsold_players_query.filter(~Player.id.in_(captain_ids))
    if excluded_player_ids:
        unsold_players_query = unsold_players_query.filter(~Player.id.in_(excluded_player_ids))
    unsold_players = unsold_players_query.order_by(Player.name.asc()).all()
    active_auction = _get_active_auction()

    category_options = sorted(set(_categories_payload()))
    return render_template(
        'dashboard.html',
        tab=tab,
        players=players,
        teams=teams,
        unsold_players=unsold_players,
        active_auction=active_auction,
        category_options=category_options,
        org_logo_url=_photo_url(settings.org_logo_path),
        active_season=active_season,
        excluded_player_ids=excluded_player_ids,
    )


@app.route('/auctioneer')
def auctioneer():
    return redirect(url_for('index', tab='auction'))


@app.route('/display')
def display():
    settings = _get_site_settings()
    return render_template('display.html', org_logo_url=_photo_url(settings.org_logo_path))


@app.route('/settings/logo', methods=['POST'])
def upload_org_logo():
    logo = request.files.get('logo')
    if not logo or not getattr(logo, 'filename', ''):
        flash('Please choose a logo image')
        return redirect(url_for('index'))

    rel = _save_org_logo(logo)
    if not rel:
        flash('Invalid logo file')
        return redirect(url_for('index'))

    settings = _get_site_settings()
    settings.org_logo_path = rel
    db.session.commit()
    flash('Organization logo updated')
    socketio.emit('auction_state', _auction_payload(_get_active_auction()))
    return redirect(url_for('index'))


@app.route('/settings/logo/clear', methods=['POST'])
def clear_org_logo():
    settings = _get_site_settings()
    settings.org_logo_path = None
    db.session.commit()
    flash('Organization logo removed')
    socketio.emit('auction_state', _auction_payload(_get_active_auction()))
    return redirect(url_for('index'))


@app.route('/categories')
def categories_page():
    categories = Category.query.order_by(Category.name.asc()).all()
    player_counts = {
        c.id: Player.query.filter_by(category=c.name).count() for c in categories
    }
    return render_template('categories.html', categories=categories, player_counts=player_counts)


@app.route('/categories/add', methods=['POST'])
def add_category():
    name = request.form.get('name', '')
    try:
        _get_or_create_category(name)
        db.session.commit()
        flash('Category added')
    except Exception as e:
        db.session.rollback()
        flash(f'Could not add category: {e}')
    return redirect(url_for('categories_page'))


@app.route('/categories/<int:category_id>/aliases/add', methods=['POST'])
def add_category_alias(category_id: int):
    category = Category.query.get_or_404(category_id)
    alias = request.form.get('alias', '')
    try:
        _add_alias(category, alias)
        db.session.commit()
        flash('Alias added')
    except Exception as e:
        db.session.rollback()
        flash(f'Could not add alias: {e}')
    return redirect(url_for('categories_page'))


@app.route('/aliases/<int:alias_id>/delete', methods=['POST'])
def delete_category_alias(alias_id: int):
    alias = CategoryAlias.query.get_or_404(alias_id)
    db.session.delete(alias)
    db.session.commit()
    flash('Alias deleted')
    return redirect(url_for('categories_page'))


@app.route('/categories/<int:category_id>/delete', methods=['POST'])
def delete_category(category_id: int):
    category = Category.query.get_or_404(category_id)

    in_use = Player.query.filter_by(category=category.name).first() is not None
    if in_use:
        flash('Cannot delete a category that is in use by players')
        return redirect(url_for('categories_page'))

    db.session.delete(category)
    db.session.commit()
    flash('Category deleted')
    return redirect(url_for('categories_page'))


@app.route('/uploads/<path:filename>')
def uploaded_file(filename):
    return send_from_directory(app.config['UPLOAD_FOLDER'], filename)


@app.route('/api/state')
def api_state():
    return _auction_payload(_get_active_auction())


@app.route('/api/auction/<int:auction_id>/bids')
def api_auction_bids(auction_id: int):
    auction = Auction.query.get_or_404(auction_id)
    bids = (
        Bid.query.filter_by(auction_id=auction.id)
        .order_by(Bid.created_at.asc(), Bid.id.asc())
        .all()
    )
    return {
        'auctionId': auction.id,
        'status': auction.status,
        'basePrice': auction.base_price,
        'currentBid': auction.current_bid,
        'bids': [
            {
                'id': b.id,
                'teamId': b.team_id,
                'teamAcronym': b.team.acronym,
                'teamName': b.team.name,
                'amount': b.amount,
                'at': b.created_at.isoformat() + 'Z',
            } for b in bids
        ],
    }

@app.route('/teams', methods=['GET', 'POST'])
def teams():
    return redirect(url_for('index', tab='teams'))


@app.route('/teams/archived')
def archived_teams():
    teams = (
        Team.query
        .filter(Team.is_archived.is_(True))
        .order_by(Team.name.asc())
        .all()
    )
    # Prefer SeasonAssignment roster after close-season (live Player.team_id is cleared).
    roster_by_team: dict[int, list] = {}
    for t in teams:
        assignments = (
            SeasonAssignment.query
            .filter_by(team_id=t.id)
            .options(joinedload(SeasonAssignment.player))
            .order_by(SeasonAssignment.is_captain.desc(), SeasonAssignment.id.asc())
            .all()
        )
        if assignments:
            roster_by_team[t.id] = [
                {
                    'name': a.player.name if a.player else '—',
                    'roll_no': a.player.roll_no if a.player else '',
                    'category': a.player.category if a.player else '',
                    'is_captain': bool(a.is_captain),
                    'sold_price': int(a.sold_price or 0),
                    'from_snapshot': True,
                }
                for a in assignments
            ]
        else:
            roster_by_team[t.id] = [
                {
                    'name': p.name,
                    'roll_no': p.roll_no,
                    'category': p.category,
                    'is_captain': bool(p.is_captain),
                    'sold_price': int(p.sold_price or 0),
                    'from_snapshot': False,
                }
                for p in t.players
            ]
    return render_template(
        'archived_teams.html',
        teams=teams,
        roster_by_team=roster_by_team,
    )


@app.route('/bids')
def bids_logs():
    seasons = Season.query.order_by(Season.id.desc()).all()
    active = _get_active_season()
    season_id_raw = request.args.get('season_id', '').strip()
    if season_id_raw.isdigit():
        season_id = int(season_id_raw)
    elif active:
        season_id = active.id
    else:
        season_id = None

    q = Bid.query.options(
        joinedload(Bid.team),
        joinedload(Bid.auction).joinedload(Auction.player),
    )
    if season_id is not None:
        q = q.filter(Bid.season_id == season_id)
    bids = q.order_by(Bid.created_at.desc(), Bid.id.desc()).all()
    return render_template(
        'bids.html',
        bids=bids,
        seasons=seasons,
        selected_season_id=season_id,
        active_season=active,
    )


@app.route('/bids/<int:bid_id>/delete', methods=['POST'])
def delete_bid_log(bid_id: int):
    bid = Bid.query.get_or_404(bid_id)
    active = _get_active_season()
    if active and bid.season_id and bid.season_id != active.id:
        flash('Cannot delete bids from a closed season')
        return redirect(url_for('bids_logs', season_id=bid.season_id))

    auction_id = bid.auction_id
    season_id = bid.season_id
    db.session.delete(bid)

    auction = Auction.query.get(auction_id)
    if auction and auction.status == 'ACTIVE':
        _recompute_active_auction_from_bids(auction)

    db.session.commit()
    socketio.emit('auction_state', _auction_payload(_get_active_auction()))
    flash('Bid log deleted')
    return redirect(url_for('bids_logs', season_id=season_id or (active.id if active else None)))


@app.route('/bids/clear', methods=['POST'])
def clear_bid_logs():
    active = _get_active_season()
    if not active:
        flash('No active season')
        return redirect(url_for('bids_logs'))

    Bid.query.filter_by(season_id=active.id).delete(synchronize_session=False)
    active_auction = _get_active_auction()
    if active_auction:
        _recompute_active_auction_from_bids(active_auction)
    db.session.commit()
    socketio.emit('auction_state', _auction_payload(_get_active_auction()))
    flash(f'Cleared bid logs for {active.name} only')
    return redirect(url_for('bids_logs', season_id=active.id))


@app.route('/seasons/close', methods=['POST'])
def close_season():
    new_name = request.form.get('new_season_name', '').strip() or None
    try:
        closed, opened = _close_active_season(new_season_name=new_name)
        socketio.emit('auction_state', _auction_payload(_get_active_auction()))
        flash(f'Closed {closed.name}. Opened {opened.name}. Create new teams for the new season.')
    except ValueError as e:
        flash(str(e))
    except Exception as e:
        db.session.rollback()
        flash(f'Failed to close season: {e}')
    return redirect(url_for('index', tab='teams'))


@app.route('/api/players/<int:player_id>/history')
def api_player_history(player_id: int):
    player = Player.query.get_or_404(player_id)
    return jsonify({
        'player': {
            'id': player.id,
            'name': player.name,
            'rollNo': player.roll_no,
            'category': player.category,
        },
        'history': _player_auction_history(player),
    })


@app.route('/api/players/<int:player_id>/detail')
def api_player_detail(player_id: int):
    player = Player.query.get_or_404(player_id)
    return jsonify(_player_detail_dict(player))


@app.route('/players/<int:player_id>')
def player_detail(player_id: int):
    player = Player.query.get_or_404(player_id)
    detail = _player_detail_dict(player)
    settings = _get_site_settings()
    return render_template(
        'player_detail.html',
        player=player,
        detail=detail,
        org_logo_url=_photo_url(settings.org_logo_path),
        active_season=_get_active_season(),
    )


@app.route('/players/import-performance', methods=['POST'])
def import_player_performance():
    season_name = (request.form.get('season_name') or 'Season 1').strip() or 'Season 1'
    batting = request.files.get('batting')
    bowling = request.files.get('bowling')

    if (not batting or not getattr(batting, 'filename', '')) and (
        not bowling or not getattr(bowling, 'filename', '')
    ):
        flash('Upload at least one batting or bowling leaderboard CSV')
        return redirect(url_for('index', tab='players'))

    batting_path = None
    bowling_path = None
    batting_name = None
    bowling_name = None

    try:
        if batting and getattr(batting, 'filename', ''):
            batting_name = secure_filename(batting.filename) or 'batting.csv'
            batting_path = os.path.join(app.config['UPLOAD_FOLDER'], f'perf_bat_{batting_name}')
            batting.save(batting_path)
        if bowling and getattr(bowling, 'filename', ''):
            bowling_name = secure_filename(bowling.filename) or 'bowling.csv'
            bowling_path = os.path.join(app.config['UPLOAD_FOLDER'], f'perf_bowl_{bowling_name}')
            bowling.save(bowling_path)

        summary = import_leaderboard_stats(
            batting_path,
            bowling_path,
            season_name=season_name,
            batting_filename=batting_name,
            bowling_filename=bowling_name,
        )
        unmatched = summary.get('unmatchedCsv') or []
        ambiguous = summary.get('ambiguous') or []
        msg = (
            f"Imported {summary['matched']}/{summary['csvNames']} players into "
            f"{summary['seasonName']} performance profiles"
        )
        if unmatched:
            preview = ', '.join(unmatched[:8])
            more = f' (+{len(unmatched) - 8} more)' if len(unmatched) > 8 else ''
            msg += f'. Unmatched CSV: {preview}{more}'
        if ambiguous:
            msg += f'. Ambiguous names: {", ".join(ambiguous[:5])}'
        flash(msg)
        socketio.emit('auction_state', _auction_payload(_get_active_auction()))
    except Exception as e:
        db.session.rollback()
        flash(f'Performance import failed: {e}')
    finally:
        for path in (batting_path, bowling_path):
            if path:
                try:
                    os.remove(path)
                except Exception:
                    pass

    return redirect(url_for('index', tab='players'))


@app.route('/teams/add', methods=['POST'])
def add_team():
    t_name = request.form.get('name', '').strip()
    t_acro = request.form.get('acronym', '').strip()
    t_budget = request.form.get('budget', '10000').strip()
    captain_player_id = request.form.get('captain_player_id')
    photo = request.files.get('photo')

    if not t_name or not t_acro:
        flash('Team name and acronym are required')
        return redirect(url_for('index', tab='teams'))

    active_season = _require_active_season()
    team = Team(
        name=t_name,
        acronym=t_acro,
        budget=int(t_budget) if t_budget.isdigit() else 10000,
        season_id=active_season.id,
    )
    captain_player = None
    if captain_player_id and captain_player_id.isdigit():
        captain_player = Player.query.get(int(captain_player_id))
        if captain_player:
            team.captain_player_id = captain_player.id
    team.photo_path = _save_optional_photo(photo)

    db.session.add(team)
    db.session.commit()

    # Enforce: captains cannot be auctioned; assign them to their team.
    if captain_player:
        captain_player.is_captain = True
        captain_player.team_id = team.id
        db.session.commit()
        _upsert_season_assignment(
            season_id=active_season.id,
            player=captain_player,
            team_id=team.id,
            sold_price=0,
            is_captain=True,
        )
        db.session.commit()

    flash(f'Team {t_name} added to {active_season.name}!')
    return redirect(url_for('index', tab='teams'))


@app.route('/players/add', methods=['POST'])
def add_player():
    roll_no = request.form.get('roll_no', '').strip()
    name = request.form.get('name', '').strip()
    mobile_no = request.form.get('mobile_no', '').strip()
    category = _resolve_category(request.form.get('category', ''))
    batting_hand = request.form.get('batting_hand', '').strip() or None
    bowling_hand = request.form.get('bowling_hand', '').strip() or None
    bowling_style = request.form.get('bowling_style', '').strip() or None
    photo = request.files.get('photo')

    if not roll_no or not name or not category:
        flash('Roll no, name, and category are required')
        return redirect(url_for('index', tab='players'))

    if Player.query.filter_by(roll_no=roll_no).first():
        flash('Roll no already exists')
        return redirect(url_for('index', tab='players'))

    player = Player(
        roll_no=roll_no,
        name=name,
        mobile_no=mobile_no or '',
        category=category,
        batting_hand=batting_hand,
        bowling_hand=bowling_hand,
        bowling_style=bowling_style,
        photo_path=_save_optional_photo(photo),
        is_captain=False,
    )
    db.session.add(player)
    db.session.commit()
    flash(f'Player {name} added!')
    return redirect(url_for('index', tab='players'))


@app.route('/players/unsold/reset', methods=['POST'])
def reset_unsold_players():
    # Reset only eligible UNSOLD pool players back to PENDING.
    # Does not touch SOLD / assigned / captain players.
    q = Player.query.filter_by(is_sold=False, team_id=None)
    q = q.filter((Player.is_captain.is_(False)) | (Player.is_captain.is_(None)))
    q = q.filter(Player.auction_tag == 'UNSOLD')

    players = q.all()
    count = len(players)
    for p in players:
        p.auction_tag = 'PENDING'

    db.session.commit()
    socketio.emit('auction_state', _auction_payload(_get_active_auction()))
    flash(f'Reset {count} UNSOLD player(s) back to PENDING')
    return redirect(url_for('index', tab='auction'))

@app.route('/upload', methods=['POST'])
def upload_file():
    if 'file' not in request.files:
        return redirect(url_for('index'))
    file = request.files['file']
    if file.filename == '':
        return redirect(url_for('index'))

    if file:
        filename = secure_filename(file.filename)
        path = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        file.save(path)
        process_csv_smartly(path)
        flash('Players uploaded!')
        return redirect(url_for('index'))

# (Reuse the same process_csv_smartly function from previous step here)
def process_csv_smartly(filepath):
    df = pd.read_csv(filepath)
    df.columns = df.columns.str.strip().str.upper()
    spec_cols = [col for col in df.columns if 'SPECIFIC ROLE' in col]

    # Detect a photo column (path within project dir). Example headers: PHOTO, PHOTO URL, IMAGE.
    photo_cols = [c for c in df.columns if any(k in c for k in ['PHOTO', 'IMAGE', 'PIC'])]
    photo_col = photo_cols[0] if photo_cols else None

    for _, row in df.iterrows():
        r_no = str(row.get('ROLL NO:', '') or row.get('ROLL NO', '')).strip()
        if not r_no or r_no.lower() == 'nan': continue
        existing = Player.query.filter_by(roll_no=r_no).first()
        if existing:
            # Optional: if existing player has no photo, allow CSV to populate it.
            if photo_col and not getattr(existing, 'photo_path', None):
                ref = row.get(photo_col)
                imported = _import_photo_from_ref(ref)
                if imported:
                    existing.photo_path = imported
                    db.session.add(existing)
            continue

        raw_specs = ""
        for col in spec_cols:
            val = str(row[col]).upper()
            if val and val != 'NAN': raw_specs += " " + val
        
        bat_hand = "Right"
        if re.search(r'LEFT.*BAT', raw_specs) or "LEFTHAND BAT" in raw_specs: bat_hand = "Left"

        bowl_hand = "Right"
        if re.search(r'LEFT.*ARM', raw_specs) or re.search(r'LEFT.*BOWL', raw_specs): bowl_hand = "Left"
        
        bowl_style = None
        if "SPIN" in raw_specs: bowl_style = "Spin"
        elif "PACE" in raw_specs or "FAST" in raw_specs: bowl_style = "Pace"

        imported_photo = None
        if photo_col:
            imported_photo = _import_photo_from_ref(row.get(photo_col))

        mobile_val = str(row.get('MOBILE NO:', '') or row.get('MOBILE NO', '')).strip()
        if mobile_val.lower() == 'nan':
            mobile_val = ''

        category_val = _resolve_category(
            str(row.get('PLAYER ROLE:', '') or row.get('PLAYER ROLE', '')).strip(),
            create_if_missing=True,
        )
        if not category_val:
            continue

        new_player = Player(
            name=str(row.get('NAME:', '') or row.get('NAME', '')).strip(),
            roll_no=r_no,
            mobile_no=mobile_val,
            category=category_val,
            batting_hand=bat_hand,
            bowling_hand=bowl_hand,
            bowling_style=bowl_style,
            photo_path=imported_photo,
        )
        db.session.add(new_player)
    db.session.commit()


@socketio.on('connect')
def on_connect():
    emit('auction_state', _auction_payload(_get_active_auction()))


@socketio.on('start_auction')
def start_auction(data):
    player_id = int(data.get('playerId'))
    base_price = int(data.get('basePrice', 0))
    min_increment = int(data.get('minIncrement', 50))

    if min_increment <= 0:
        emit('error_message', {'message': 'Minimum increment must be > 0'})
        return

    player = Player.query.get(player_id)
    if not player:
        emit('error_message', {'message': 'Player not found'})
        return
    if getattr(player, 'is_captain', False) or Team.query.filter_by(captain_player_id=player.id).first():
        emit('error_message', {'message': 'Captains cannot participate in bidding'})
        return
    if player.is_sold or player.team_id is not None:
        emit('error_message', {'message': 'Player is already sold'})
        return
    if _is_excluded_from_active_season(player.id):
        emit('error_message', {'message': 'Player is excluded from this season\'s auction'})
        return

    existing = _get_active_auction()
    if existing:
        _finalize_auction_as_unsold(existing)

    season = _require_active_season()
    auction = Auction(
        player_id=player.id,
        status='ACTIVE',
        base_price=base_price,
        current_bid=base_price,
        min_increment=min_increment,
        leading_team_id=None,
        season_id=season.id,
        started_at=datetime.utcnow(),
    )
    db.session.add(auction)
    db.session.commit()

    socketio.emit('auction_state', _auction_payload(auction))


@socketio.on('start_random_auction')
def start_random_auction(data):
    category = (data.get('category') or '').strip() or None
    base_price = int(data.get('basePrice', 0))
    min_increment = int(data.get('minIncrement', 50))

    if min_increment <= 0:
        emit('error_message', {'message': 'Minimum increment must be > 0'})
        return

    player, pool = _pick_next_player_for_auction(category)
    if not player:
        emit('error_message', {'message': 'No eligible players in this category'})
        return

    existing = _get_active_auction()
    if existing:
        _finalize_auction_as_unsold(existing)

    season = _require_active_season()
    auction = Auction(
        player_id=player.id,
        status='ACTIVE',
        base_price=base_price,
        current_bid=base_price,
        min_increment=min_increment,
        leading_team_id=None,
        season_id=season.id,
        started_at=datetime.utcnow(),
    )
    db.session.add(auction)
    db.session.commit()
    socketio.emit('auction_state', _auction_payload(auction))


@socketio.on('bid_increment')
def bid_increment(data):
    auction = _get_active_auction()
    if not auction:
        emit('error_message', {'message': 'No active auction'})
        return

    team_id = int(data.get('teamId'))
    is_opening = auction.leading_team_id is None

    if is_opening:
        # First claim locks the player at base price (no increment required).
        new_amount = int(auction.base_price)
    else:
        increment = int(data.get('increment', auction.min_increment))
        if increment <= 0:
            emit('error_message', {'message': 'Increment must be > 0'})
            return
        new_amount = auction.current_bid + increment

    team = Team.query.get(team_id)
    if not team:
        emit('error_message', {'message': 'Team not found'})
        return
    if bool(getattr(team, 'is_archived', False)):
        emit('error_message', {'message': f"{team.acronym} is archived and cannot bid"})
        return

    remaining = team.budget - team.budget_used
    if new_amount > remaining:
        emit('error_message', {'message': f"{team.acronym} doesn't have enough purse for {new_amount} (remaining {remaining})"})
        return

    auction.current_bid = new_amount
    auction.leading_team_id = team.id
    if not auction.season_id:
        auction.season_id = team.season_id or (_get_active_season().id if _get_active_season() else None)
    db.session.add(Bid(
        auction_id=auction.id,
        team_id=team.id,
        amount=new_amount,
        season_id=auction.season_id,
    ))
    db.session.commit()

    socketio.emit('auction_state', _auction_payload(auction))


@socketio.on('undo_last_bid')
def undo_last_bid():
    auction = _get_active_auction()
    if not auction:
        emit('error_message', {'message': 'No active auction'})
        return
    if auction.status != 'ACTIVE':
        emit('error_message', {'message': 'Undo is only allowed for active auctions'})
        return

    last_bid = (
        Bid.query.filter_by(auction_id=auction.id)
        .order_by(Bid.created_at.desc(), Bid.id.desc())
        .first()
    )
    if not last_bid:
        emit('error_message', {'message': 'No bids to undo'})
        return

    db.session.delete(last_bid)
    db.session.flush()
    _recompute_active_auction_from_bids(auction)
    db.session.commit()
    socketio.emit('auction_state', _auction_payload(auction))


@socketio.on('undo_bid')
def undo_bid(data):
    auction = _get_active_auction()
    if not auction:
        emit('error_message', {'message': 'No active auction'})
        return
    if auction.status != 'ACTIVE':
        emit('error_message', {'message': 'Undo is only allowed for active auctions'})
        return

    bid_id = data.get('bidId')
    if not bid_id:
        emit('error_message', {'message': 'Missing bidId'})
        return

    bid = Bid.query.get(int(bid_id))
    if not bid or bid.auction_id != auction.id:
        emit('error_message', {'message': 'Bid not found for active auction'})
        return

    last_bid = (
        Bid.query.filter_by(auction_id=auction.id)
        .order_by(Bid.created_at.desc(), Bid.id.desc())
        .first()
    )
    if not last_bid or last_bid.id != bid.id:
        emit('error_message', {'message': 'Only the latest bid can be undone'})
        return

    db.session.delete(bid)
    db.session.flush()
    _recompute_active_auction_from_bids(auction)
    db.session.commit()
    socketio.emit('auction_state', _auction_payload(auction))


@socketio.on('sell_player')
def sell_player():
    auction = _get_active_auction()
    if not auction:
        emit('error_message', {'message': 'No active auction'})
        return
    if not auction.leading_team_id:
        emit('error_message', {'message': 'No leading team to sell to'})
        return

    team = Team.query.get(auction.leading_team_id)
    if not team:
        emit('error_message', {'message': 'Leading team no longer exists'})
        return
    if bool(getattr(team, 'is_archived', False)):
        emit('error_message', {'message': f"{team.acronym} is archived and cannot buy"})
        return
    player = auction.player
    if not player:
        emit('error_message', {'message': 'Player not found for active auction'})
        return
    price = auction.current_bid
    remaining = team.budget - team.budget_used
    if price > remaining:
        emit('error_message', {'message': f"{team.acronym} doesn't have enough purse to buy at {price}"})
        return

    player.is_sold = True
    player.sold_price = price
    player.team_id = team.id
    player.auction_tag = 'SOLD'
    team.budget_used += price

    auction.status = 'SOLD'
    auction.ended_at = datetime.utcnow()
    if not auction.season_id:
        auction.season_id = team.season_id or (_get_active_season().id if _get_active_season() else None)

    if auction.season_id:
        _upsert_season_assignment(
            season_id=auction.season_id,
            player=player,
            team_id=team.id,
            sold_price=price,
            is_captain=False,
            auction_id=auction.id,
        )

    db.session.commit()
    socketio.emit('auction_state', _auction_payload(_get_active_auction()))
    socketio.emit('sold_notice', {
        'player': {'name': player.name, 'rollNo': player.roll_no},
        'team': {'name': team.name, 'acronym': team.acronym},
        'price': price,
    })


@app.route('/players/<int:player_id>/update', methods=['POST'])
def update_player(player_id: int):
    player = Player.query.get_or_404(player_id)

    roll_no = request.form.get('roll_no', '').strip()
    name = request.form.get('name', '').strip()
    mobile_no = request.form.get('mobile_no', '').strip()
    category = _resolve_category(request.form.get('category', ''))
    # Allow clearing batting/bowling hands (optional fields)
    batting_hand = request.form.get('batting_hand', '').strip() or None
    bowling_hand = request.form.get('bowling_hand', '').strip() or None
    bowling_style = request.form.get('bowling_style', '').strip() or None
    photo = request.files.get('photo')

    if not roll_no or not name or not category:
        flash('Roll no, name, and category are required')
        return redirect(url_for('index', tab='players'))

    existing = Player.query.filter(Player.roll_no == roll_no, Player.id != player.id).first()
    if existing:
        flash('Roll no already exists')
        return redirect(url_for('index', tab='players'))

    player.roll_no = roll_no
    player.name = name
    player.mobile_no = mobile_no or ''
    player.category = category
    player.batting_hand = batting_hand
    player.bowling_hand = bowling_hand
    player.bowling_style = bowling_style

    new_photo = _save_optional_photo(photo)
    if new_photo:
        player.photo_path = new_photo

    db.session.commit()
    flash('Player updated')
    return redirect(url_for('index', tab='players'))


@app.route('/players/<int:player_id>/delete', methods=['POST'])
def delete_player(player_id: int):
    player = Player.query.get_or_404(player_id)

    if getattr(player, 'is_captain', False) or Team.query.filter_by(captain_player_id=player.id).first():
        flash('Cannot delete a captain player')
        return redirect(url_for('index', tab='players'))
    if player.is_sold or player.team_id is not None:
        flash('Cannot delete a player assigned to a team or sold')
        return redirect(url_for('index', tab='players'))
    if Auction.query.filter_by(player_id=player.id).first():
        flash('Cannot delete player with auction history')
        return redirect(url_for('index', tab='players'))

    db.session.delete(player)
    db.session.commit()
    flash('Player deleted')
    return redirect(url_for('index', tab='players'))


@app.route('/players/<int:player_id>/exclude', methods=['POST'])
def exclude_player(player_id: int):
    player = Player.query.get_or_404(player_id)
    season = _require_active_season()

    if getattr(player, 'is_captain', False) or Team.query.filter_by(captain_player_id=player.id).first():
        flash('Captains are already out of the auction pool')
        return redirect(url_for('index', tab='players'))
    if player.is_sold or player.team_id is not None:
        flash('Sold/assigned players are already out of the auction pool')
        return redirect(url_for('index', tab='players'))

    note = (request.form.get('note') or '').strip() or None
    _exclude_player(season.id, player.id, note=note)
    db.session.commit()
    socketio.emit('auction_state', _auction_payload(_get_active_auction()))
    flash(f'{player.name} excluded from {season.name}')
    return redirect(url_for('index', tab='players'))


@app.route('/players/<int:player_id>/include', methods=['POST'])
def include_player(player_id: int):
    player = Player.query.get_or_404(player_id)
    season = _require_active_season()
    removed = _include_player(season.id, player.id)
    db.session.commit()
    if removed:
        socketio.emit('auction_state', _auction_payload(_get_active_auction()))
        flash(f'{player.name} included in {season.name} pipeline')
    else:
        flash(f'{player.name} was not excluded from {season.name}')
    return redirect(url_for('index', tab='players'))


@app.route('/players/exclude-missing-from-csv', methods=['POST'])
def exclude_missing_from_csv():
    """Exclude active-season players whose roll numbers are absent from the uploaded roster CSV."""
    if 'file' not in request.files:
        flash('No CSV file provided')
        return redirect(url_for('index', tab='players'))
    file = request.files['file']
    if not file or file.filename == '':
        flash('No CSV file selected')
        return redirect(url_for('index', tab='players'))

    season = _require_active_season()
    filename = secure_filename(file.filename)
    path = os.path.join(app.config['UPLOAD_FOLDER'], filename)
    file.save(path)

    try:
        df = pd.read_csv(path)
        df.columns = df.columns.str.strip().str.upper()
        roster_rolls = set()
        for _, row in df.iterrows():
            r_no = str(row.get('ROLL NO:', '') or row.get('ROLL NO', '')).strip()
            if r_no and r_no.lower() != 'nan':
                roster_rolls.add(r_no)
    except Exception as e:
        flash(f'Could not parse CSV: {e}')
        return redirect(url_for('index', tab='players'))

    if not roster_rolls:
        flash('CSV had no roll numbers (need ROLL NO: or ROLL NO column)')
        return redirect(url_for('index', tab='players'))

    note = (request.form.get('note') or '').strip() or f'Absent from roster CSV ({filename})'
    created = 0
    already = 0
    skipped_live = 0

    for player in Player.query.all():
        if player.roll_no in roster_rolls:
            continue
        # Live captains / sold / assigned are already out of the pool; skip creating noise rows.
        if getattr(player, 'is_captain', False) or Team.query.filter_by(captain_player_id=player.id).first():
            skipped_live += 1
            continue
        if player.is_sold or player.team_id is not None:
            skipped_live += 1
            continue
        existing = SeasonExclusion.query.filter_by(season_id=season.id, player_id=player.id).first()
        if existing:
            already += 1
            continue
        _exclude_player(season.id, player.id, note=note)
        created += 1

    db.session.commit()
    socketio.emit('auction_state', _auction_payload(_get_active_auction()))
    flash(
        f'Excluded {created} player(s) from {season.name} '
        f'({already} already excluded, {skipped_live} skipped sold/captain/assigned; '
        f'{len(roster_rolls)} rolls in CSV)'
    )
    return redirect(url_for('index', tab='players'))


@app.route('/teams/<int:team_id>/update', methods=['POST'])
def update_team(team_id: int):
    team = Team.query.get_or_404(team_id)

    name = request.form.get('name', '').strip()
    acronym = request.form.get('acronym', '').strip()
    budget_raw = request.form.get('budget', str(team.budget)).strip()
    captain_player_id = request.form.get('captain_player_id')
    photo = request.files.get('photo')

    if not name or not acronym:
        flash('Team name and acronym are required')
        return redirect(url_for('index', tab='teams'))

    team.name = name
    team.acronym = acronym
    if budget_raw.isdigit():
        team.budget = int(budget_raw)

    new_photo = _save_optional_photo(photo)
    if new_photo:
        team.photo_path = new_photo

    # Captain reassignment:
    # - New captain gets is_captain=True and is assigned to this team.
    # - Old captain is_captain=False (keeps team assignment).
    old_captain_id = team.captain_player_id
    new_captain = None
    if captain_player_id and captain_player_id.isdigit():
        new_captain = Player.query.get(int(captain_player_id))

    if new_captain and new_captain.id != old_captain_id:
        if old_captain_id:
            old = Player.query.get(old_captain_id)
            if old:
                old.is_captain = False
        team.captain_player_id = new_captain.id
        new_captain.is_captain = True
        new_captain.team_id = team.id
    elif not captain_player_id:
        # Clearing captain
        if old_captain_id:
            old = Player.query.get(old_captain_id)
            if old:
                old.is_captain = False
        team.captain_player_id = None

    db.session.commit()
    flash('Team updated')
    return redirect(url_for('index', tab='teams'))


@app.route('/teams/<int:team_id>/refund_player/<int:player_id>', methods=['POST'])
def refund_player_from_team(team_id: int, player_id: int):
    """Remove a SOLD player from a team and refund their sold_price back to purse.

    This is an admin correction tool: it does not delete auction/bid history.
    """
    team = Team.query.get_or_404(team_id)
    player = Player.query.get_or_404(player_id)

    if player.team_id != team.id:
        flash('Player is not assigned to this team')
        return redirect(url_for('index', tab='teams'))

    if getattr(player, 'is_captain', False) or team.captain_player_id == player.id:
        flash('Cannot remove/refund a captain')
        return redirect(url_for('index', tab='teams'))

    if not player.is_sold:
        flash('Only SOLD players can be refunded')
        return redirect(url_for('index', tab='teams'))

    refund_amount = int(player.sold_price or 0)
    if refund_amount <= 0:
        flash('Invalid sold price for refund')
        return redirect(url_for('index', tab='teams'))

    # Refund purse and unassign player
    team.budget_used = max(0, int(team.budget_used or 0) - refund_amount)
    player.is_sold = False
    player.sold_price = 0
    player.team_id = None
    player.auction_tag = 'PENDING'

    db.session.commit()

    # Push live update to dashboard + big screen
    socketio.emit('auction_state', _auction_payload(_get_active_auction()))
    flash(f"Removed {player.name} and refunded {refund_amount} points to {team.acronym}")
    return redirect(url_for('index', tab='teams'))


@app.route('/teams/<int:team_id>/delete', methods=['POST'])
def delete_team(team_id: int):
    team = Team.query.get_or_404(team_id)

    # Refuse deleting teams that belong to a closed season or have season assignment history.
    season = team.season
    if season and season.status == 'CLOSED':
        flash('Cannot delete a team from a closed season. Use Flask-Admin only if you must purge.')
        return redirect(url_for('archived_teams'))
    if SeasonAssignment.query.filter_by(team_id=team.id).first():
        flash('Cannot delete a team with season assignment history. Archive it instead, or purge via Flask-Admin.')
        return redirect(url_for('index', tab='teams') if not team.is_archived else url_for('archived_teams'))

    # Hard delete: remove all data related to this team.
    # - delete bids made by this team
    # - detach any players assigned to this team (and reset them to be re-auctionable)
    # - clear/cancel auctions that reference this team as the leading team

    # Unassign all players (including captain) so the team can be deleted cleanly.
    assigned_players = Player.query.filter_by(team_id=team.id).all()
    for p in assigned_players:
        if p.is_sold:
            p.is_sold = False
            p.sold_price = 0
        if getattr(p, 'is_captain', False):
            p.is_captain = False
        p.team_id = None
        p.auction_tag = 'PENDING'

    # Delete all bids placed by this team.
    Bid.query.filter_by(team_id=team.id).delete(synchronize_session=False)

    # If any auctions reference this team as leading team, clear it.
    # If an auction was SOLD to this team, cancel the sale (set UNSOLD).
    affected_auctions = Auction.query.filter_by(leading_team_id=team.id).all()
    for a in affected_auctions:
        a.leading_team_id = None
        if a.status == 'ACTIVE':
            _recompute_active_auction_from_bids(a)
        elif a.status == 'SOLD':
            a.status = 'UNSOLD'
            a.current_bid = a.base_price
            a.ended_at = datetime.utcnow()

    team.captain_player_id = None

    db.session.delete(team)
    db.session.commit()
    socketio.emit('auction_state', _auction_payload(_get_active_auction()))
    flash('Team deleted')
    return redirect(url_for('index', tab='teams'))


@app.route('/teams/<int:team_id>/archive', methods=['POST'])
def archive_team(team_id: int):
    team = Team.query.get_or_404(team_id)
    team.is_archived = True
    db.session.commit()
    socketio.emit('auction_state', _auction_payload(_get_active_auction()))
    flash('Team archived (history preserved; bidding disabled)')
    return redirect(url_for('index', tab='teams'))


@app.route('/teams/<int:team_id>/unarchive', methods=['POST'])
def unarchive_team(team_id: int):
    team = Team.query.get_or_404(team_id)
    if team.season and team.season.status == 'CLOSED':
        flash('Cannot unarchive a team from a closed season. Create new teams in the active season instead.')
        return redirect(url_for('archived_teams'))
    active = _get_active_season()
    if active and team.season_id and team.season_id != active.id:
        flash('Cannot unarchive a team that does not belong to the active season.')
        return redirect(url_for('archived_teams'))
    team.is_archived = False
    db.session.commit()
    socketio.emit('auction_state', _auction_payload(_get_active_auction()))
    flash('Team unarchived')
    return redirect(url_for('index', tab='teams'))


@socketio.on('mark_unsold')
def mark_unsold():
    auction = _get_active_auction()
    if not auction:
        emit('error_message', {'message': 'No active auction'})
        return

    _finalize_auction_as_unsold(auction)
    db.session.commit()
    socketio.emit('auction_state', _auction_payload(_get_active_auction()))

if __name__ == '__main__':
    with app.app_context():
        ensure_schema()
    host = os.environ.get('AUCTION_HOST', '127.0.0.1')

    # Default Flask port is 5000, but on Windows this is sometimes already occupied.
    # Supports either env var (AUCTION_PORT) or a positional CLI arg: `python app.py 7000`.
    port_raw = os.environ.get('AUCTION_PORT', '').strip()
    if len(sys.argv) > 1 and str(sys.argv[1]).strip().isdigit():
        port_raw = str(sys.argv[1]).strip()
    port = int(port_raw) if port_raw else 5000

    socketio.run(app, debug=True, allow_unsafe_werkzeug=True, host=host, port=port)