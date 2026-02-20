import json
import os
import sys
from datetime import datetime
from pathlib import Path

from flask import Flask, flash, redirect, render_template, request, url_for
from flask_sqlalchemy import SQLAlchemy
from flask_socketio import SocketIO, emit, join_room


def _project_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _auction_db_path() -> Path:
    return _project_root() / 'auction_system' / 'instance' / 'auction.db'


def _sqlite_uri(path: Path) -> str:
    # SQLAlchemy expects: sqlite:///C:/path/to/db
    return f"sqlite:///{path.resolve().as_posix()}"


app = Flask(__name__)
app.secret_key = os.environ.get('SCOREBOARD_SECRET_KEY', 'scoreboard-dev-key')
app.config['SQLALCHEMY_DATABASE_URI'] = _sqlite_uri(_auction_db_path())
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

# Use threading to match your existing auction app configuration.
db = SQLAlchemy(app)
socketio = SocketIO(app, cors_allowed_origins='*', async_mode='threading', serve_client=True)


# --- Read-only models (from auction app DB) ---


class Team(db.Model):
    __tablename__ = 'team'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    acronym = db.Column(db.String(10), nullable=False)
    is_archived = db.Column(db.Boolean, default=False)


class Player(db.Model):
    __tablename__ = 'player'

    id = db.Column(db.Integer, primary_key=True)
    roll_no = db.Column(db.String(20))
    name = db.Column(db.String(100), nullable=False)
    team_id = db.Column(db.Integer)
    is_captain = db.Column(db.Boolean, default=False)


# --- Scoreboard models (new tables in the same SQLite DB) ---


class CricketMatch(db.Model):
    __tablename__ = 'cricket_match'

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    status = db.Column(db.String(20), default='LIVE')  # LIVE | COMPLETED

    team1_id = db.Column(db.Integer, nullable=False)
    team2_id = db.Column(db.Integer, nullable=False)

    overs_limit = db.Column(db.Integer, nullable=True)  # e.g. 20 for T20; None for unlimited

    batting_first_team_id = db.Column(db.Integer, nullable=False)

    title = db.Column(db.String(120), nullable=True)  # optional display name


class CricketInnings(db.Model):
    __tablename__ = 'cricket_innings'

    id = db.Column(db.Integer, primary_key=True)
    match_id = db.Column(db.Integer, nullable=False, index=True)
    innings_no = db.Column(db.Integer, nullable=False)  # 1 or 2

    status = db.Column(db.String(20), default='LIVE')  # LIVE | COMPLETED

    batting_team_id = db.Column(db.Integer, nullable=False)
    bowling_team_id = db.Column(db.Integer, nullable=False)

    runs = db.Column(db.Integer, default=0)
    wickets = db.Column(db.Integer, default=0)
    balls = db.Column(db.Integer, default=0)  # legal balls only

    wides = db.Column(db.Integer, default=0)
    no_balls = db.Column(db.Integer, default=0)
    byes = db.Column(db.Integer, default=0)
    leg_byes = db.Column(db.Integer, default=0)

    striker_player_id = db.Column(db.Integer, nullable=True)
    non_striker_player_id = db.Column(db.Integer, nullable=True)
    bowler_player_id = db.Column(db.Integer, nullable=True)

    target = db.Column(db.Integer, nullable=True)  # only for innings 2

    updated_at = db.Column(db.DateTime, default=datetime.utcnow)


class CricketEvent(db.Model):
    __tablename__ = 'cricket_event'

    id = db.Column(db.Integer, primary_key=True)
    innings_id = db.Column(db.Integer, nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    kind = db.Column(db.String(30), nullable=False)
    payload_json = db.Column(db.Text, nullable=True)

    state_before_json = db.Column(db.Text, nullable=False)


def ensure_schema():
    """Create scoreboard tables if they don't exist."""
    db.create_all()


# --- Helpers ---


def _overs_str(balls: int) -> str:
    balls = int(balls or 0)
    return f"{balls // 6}.{balls % 6}"


def _team_name(team_id: int) -> str:
    t = Team.query.get(team_id)
    return t.name if t else f"Team {team_id}"


def _team_acronym(team_id: int) -> str:
    t = Team.query.get(team_id)
    return t.acronym if t else f"T{team_id}"


def _player_name(player_id: int | None) -> str:
    if not player_id:
        return ''
    p = Player.query.get(player_id)
    return p.name if p else ''


def _innings_snapshot(i: CricketInnings) -> dict:
    return {
        'runs': int(i.runs or 0),
        'wickets': int(i.wickets or 0),
        'balls': int(i.balls or 0),
        'wides': int(i.wides or 0),
        'no_balls': int(i.no_balls or 0),
        'byes': int(i.byes or 0),
        'leg_byes': int(i.leg_byes or 0),
        'striker_player_id': i.striker_player_id,
        'non_striker_player_id': i.non_striker_player_id,
        'bowler_player_id': i.bowler_player_id,
        'status': i.status,
        'target': i.target,
    }


def _restore_innings(i: CricketInnings, snap: dict) -> None:
    i.runs = int(snap.get('runs') or 0)
    i.wickets = int(snap.get('wickets') or 0)
    i.balls = int(snap.get('balls') or 0)
    i.wides = int(snap.get('wides') or 0)
    i.no_balls = int(snap.get('no_balls') or 0)
    i.byes = int(snap.get('byes') or 0)
    i.leg_byes = int(snap.get('leg_byes') or 0)
    i.striker_player_id = snap.get('striker_player_id')
    i.non_striker_player_id = snap.get('non_striker_player_id')
    i.bowler_player_id = snap.get('bowler_player_id')
    i.status = snap.get('status') or i.status
    i.target = snap.get('target')
    i.updated_at = datetime.utcnow()


def _swap_strike(i: CricketInnings) -> None:
    i.striker_player_id, i.non_striker_player_id = i.non_striker_player_id, i.striker_player_id


def _record_event(i: CricketInnings, kind: str, payload: dict | None) -> None:
    before = _innings_snapshot(i)
    e = CricketEvent(
        innings_id=i.id,
        kind=kind,
        payload_json=json.dumps(payload or {}, separators=(',', ':')),
        state_before_json=json.dumps(before, separators=(',', ':')),
    )
    db.session.add(e)


def _apply_runs(i: CricketInnings, runs: int) -> None:
    i.runs = int(i.runs or 0) + int(runs)
    i.balls = int(i.balls or 0) + 1

    if int(runs) % 2 == 1:
        _swap_strike(i)

    # End of over: swap strike
    if int(i.balls or 0) % 6 == 0:
        _swap_strike(i)

    i.updated_at = datetime.utcnow()


def _apply_byes(i: CricketInnings, runs: int, *, leg_bye: bool) -> None:
    i.runs = int(i.runs or 0) + int(runs)
    i.balls = int(i.balls or 0) + 1
    if leg_bye:
        i.leg_byes = int(i.leg_byes or 0) + int(runs)
    else:
        i.byes = int(i.byes or 0) + int(runs)

    if int(runs) % 2 == 1:
        _swap_strike(i)

    if int(i.balls or 0) % 6 == 0:
        _swap_strike(i)

    i.updated_at = datetime.utcnow()


def _apply_wide(i: CricketInnings, runs: int) -> None:
    # Treat provided runs as total wide runs (including the base 1).
    runs = max(1, int(runs))
    i.runs = int(i.runs or 0) + runs
    i.wides = int(i.wides or 0) + runs
    i.updated_at = datetime.utcnow()


def _apply_no_ball(i: CricketInnings, bat_runs: int) -> None:
    bat_runs = max(0, int(bat_runs))
    i.runs = int(i.runs or 0) + 1 + bat_runs
    i.no_balls = int(i.no_balls or 0) + 1

    if bat_runs % 2 == 1:
        _swap_strike(i)

    i.updated_at = datetime.utcnow()


def _apply_wicket(i: CricketInnings, out_player_id: int, next_batter_id: int | None) -> None:
    i.wickets = int(i.wickets or 0) + 1
    i.balls = int(i.balls or 0) + 1

    # Replace the out batter.
    if i.striker_player_id == out_player_id:
        i.striker_player_id = next_batter_id
    elif i.non_striker_player_id == out_player_id:
        i.non_striker_player_id = next_batter_id

    if int(i.balls or 0) % 6 == 0:
        _swap_strike(i)

    i.updated_at = datetime.utcnow()


def _current_innings(match_id: int) -> CricketInnings | None:
    return (
        CricketInnings.query
        .filter_by(match_id=match_id)
        .order_by(CricketInnings.innings_no.desc(), CricketInnings.id.desc())
        .first()
    )


def _active_innings(match_id: int) -> CricketInnings | None:
    return (
        CricketInnings.query
        .filter_by(match_id=match_id, status='LIVE')
        .order_by(CricketInnings.innings_no.desc(), CricketInnings.id.desc())
        .first()
    )


def _match_state(match_id: int) -> dict:
    m = CricketMatch.query.get_or_404(match_id)
    i = _active_innings(match_id) or _current_innings(match_id)

    innings_payload = None
    if i:
        innings_payload = {
            'id': i.id,
            'inningsNo': i.innings_no,
            'status': i.status,
            'battingTeamId': i.batting_team_id,
            'battingTeamName': _team_name(i.batting_team_id),
            'battingTeamAcronym': _team_acronym(i.batting_team_id),
            'bowlingTeamId': i.bowling_team_id,
            'bowlingTeamName': _team_name(i.bowling_team_id),
            'bowlingTeamAcronym': _team_acronym(i.bowling_team_id),
            'runs': int(i.runs or 0),
            'wickets': int(i.wickets or 0),
            'balls': int(i.balls or 0),
            'overs': _overs_str(i.balls),
            'wides': int(i.wides or 0),
            'noBalls': int(i.no_balls or 0),
            'byes': int(i.byes or 0),
            'legByes': int(i.leg_byes or 0),
            'striker': {
                'id': i.striker_player_id,
                'name': _player_name(i.striker_player_id),
            },
            'nonStriker': {
                'id': i.non_striker_player_id,
                'name': _player_name(i.non_striker_player_id),
            },
            'bowler': {
                'id': i.bowler_player_id,
                'name': _player_name(i.bowler_player_id),
            },
            'target': i.target,
            'updatedAt': (i.updated_at.isoformat() + 'Z') if i.updated_at else None,
        }

    return {
        'match': {
            'id': m.id,
            'status': m.status,
            'title': m.title or f"{_team_acronym(m.team1_id)} vs {_team_acronym(m.team2_id)}",
            'team1': {
                'id': m.team1_id,
                'name': _team_name(m.team1_id),
                'acronym': _team_acronym(m.team1_id),
            },
            'team2': {
                'id': m.team2_id,
                'name': _team_name(m.team2_id),
                'acronym': _team_acronym(m.team2_id),
            },
            'oversLimit': m.overs_limit,
            'battingFirstTeamId': m.batting_first_team_id,
            'createdAt': (m.created_at.isoformat() + 'Z') if m.created_at else None,
        },
        'innings': innings_payload,
    }


def _broadcast_state(match_id: int) -> None:
    socketio.emit('score_state', _match_state(match_id), room=f"match_{match_id}")


def _eligible_batters(team_id: int) -> list[Player]:
    return (
        Player.query
        .filter_by(team_id=team_id)
        .order_by(Player.is_captain.desc(), Player.name.asc())
        .all()
    )


def _eligible_bowlers(team_id: int) -> list[Player]:
    return (
        Player.query
        .filter_by(team_id=team_id)
        .order_by(Player.is_captain.desc(), Player.name.asc())
        .all()
    )


# --- Socket.IO ---


@socketio.on('join_match')
def on_join_match(data):
    match_id = int((data or {}).get('matchId') or 0)
    if match_id <= 0:
        emit('error_message', {'message': 'Missing matchId'})
        return
    join_room(f"match_{match_id}")
    emit('score_state', _match_state(match_id))


# --- Routes ---


@app.route('/')
def home():
    matches = CricketMatch.query.order_by(CricketMatch.id.desc()).limit(25).all()
    teams = (
        Team.query
        .filter((Team.is_archived.is_(False)) | (Team.is_archived.is_(None)))
        .order_by(Team.name.asc())
        .all()
    )
    teams_by_id = {t.id: t for t in teams}
    return render_template('home.html', matches=matches, teams=teams, teams_by_id=teams_by_id)


@app.route('/admin/match/create', methods=['POST'])
def create_match():
    team1_id = int(request.form.get('team1_id') or 0)
    team2_id = int(request.form.get('team2_id') or 0)
    batting_first_team_id = int(request.form.get('batting_first_team_id') or 0)
    overs_limit_raw = (request.form.get('overs_limit') or '').strip()
    title = (request.form.get('title') or '').strip() or None

    if not team1_id or not team2_id or team1_id == team2_id:
        flash('Pick two different teams')
        return redirect(url_for('home'))

    if batting_first_team_id not in (team1_id, team2_id):
        flash('Batting first team must be one of the selected teams')
        return redirect(url_for('home'))

    overs_limit = None
    if overs_limit_raw:
        if not overs_limit_raw.isdigit():
            flash('Overs limit must be a number')
            return redirect(url_for('home'))
        overs_limit = int(overs_limit_raw)

    m = CricketMatch(
        team1_id=team1_id,
        team2_id=team2_id,
        batting_first_team_id=batting_first_team_id,
        overs_limit=overs_limit,
        title=title,
        status='LIVE',
    )
    db.session.add(m)
    db.session.commit()

    flash('Match created')
    return redirect(url_for('admin_match', match_id=m.id))


@app.route('/admin/match/<int:match_id>')
def admin_match(match_id: int):
    m = CricketMatch.query.get_or_404(match_id)
    innings = _active_innings(match_id) or _current_innings(match_id)

    teams = {
        m.team1_id: Team.query.get(m.team1_id),
        m.team2_id: Team.query.get(m.team2_id),
    }

    next_innings_no = 1
    if innings:
        next_innings_no = 2 if innings.innings_no == 1 else 2

    startable_batting_team_id = m.batting_first_team_id if (not innings) else (
        m.team2_id if innings.batting_team_id == m.team1_id else m.team1_id
    )
    startable_bowling_team_id = m.team2_id if startable_batting_team_id == m.team1_id else m.team1_id

    target_for_next = None
    if innings and innings.innings_no == 1:
        target_for_next = int(innings.runs or 0) + 1

    batters = _eligible_batters(startable_batting_team_id)
    bowlers = _eligible_bowlers(startable_bowling_team_id)

    active_batting_team_id = innings.batting_team_id if innings else startable_batting_team_id
    active_bowling_team_id = innings.bowling_team_id if innings else startable_bowling_team_id
    active_batters = _eligible_batters(active_batting_team_id)
    active_bowlers = _eligible_bowlers(active_bowling_team_id)

    events = []
    if innings:
        events = (
            CricketEvent.query
            .filter_by(innings_id=innings.id)
            .order_by(CricketEvent.id.desc())
            .limit(12)
            .all()
        )

    overlay_url = url_for('overlay', match_id=match_id, _external=True)
    public_url = url_for('public', match_id=match_id, _external=True)

    return render_template(
        'admin.html',
        match=m,
        teams=teams,
        innings=innings,
        batters=batters,
        bowlers=bowlers,
        active_batters=active_batters,
        active_bowlers=active_bowlers,
        startable_batting_team_id=startable_batting_team_id,
        startable_bowling_team_id=startable_bowling_team_id,
        target_for_next=target_for_next,
        next_innings_no=next_innings_no,
        overlay_url=overlay_url,
        public_url=public_url,
        state=_match_state(match_id),
        recent_events=events,
    )


@app.route('/admin/match/<int:match_id>/start_innings', methods=['POST'])
def start_innings(match_id: int):
    m = CricketMatch.query.get_or_404(match_id)

    innings_no = int(request.form.get('innings_no') or 1)
    batting_team_id = int(request.form.get('batting_team_id') or 0)
    bowling_team_id = int(request.form.get('bowling_team_id') or 0)

    striker_id = int(request.form.get('striker_player_id') or 0) or None
    non_striker_id = int(request.form.get('non_striker_player_id') or 0) or None
    bowler_id = int(request.form.get('bowler_player_id') or 0) or None

    if batting_team_id not in (m.team1_id, m.team2_id) or bowling_team_id not in (m.team1_id, m.team2_id):
        flash('Invalid teams')
        return redirect(url_for('admin_match', match_id=match_id))
    if batting_team_id == bowling_team_id:
        flash('Batting and bowling team must differ')
        return redirect(url_for('admin_match', match_id=match_id))

    # Close any existing live innings.
    existing_live = _active_innings(match_id)
    if existing_live:
        existing_live.status = 'COMPLETED'

    target = None
    if innings_no == 2:
        first = CricketInnings.query.filter_by(match_id=match_id, innings_no=1).order_by(CricketInnings.id.desc()).first()
        if first:
            target = int(first.runs or 0) + 1

    i = CricketInnings(
        match_id=match_id,
        innings_no=innings_no,
        status='LIVE',
        batting_team_id=batting_team_id,
        bowling_team_id=bowling_team_id,
        striker_player_id=striker_id,
        non_striker_player_id=non_striker_id,
        bowler_player_id=bowler_id,
        target=target,
    )
    db.session.add(i)
    db.session.commit()

    _broadcast_state(match_id)
    flash('Innings started')
    return redirect(url_for('admin_match', match_id=match_id))


@app.route('/admin/innings/<int:innings_id>/action', methods=['POST'])
def innings_action(innings_id: int):
    i = CricketInnings.query.get_or_404(innings_id)
    m = CricketMatch.query.get_or_404(i.match_id)

    action = (request.form.get('action') or '').strip().upper()

    if i.status != 'LIVE':
        flash('Innings is not live')
        return redirect(url_for('admin_match', match_id=i.match_id))

    def _as_int(name: str, default: int = 0) -> int:
        raw = (request.form.get(name) or '').strip()
        if raw == '':
            return default
        try:
            return int(raw)
        except Exception:
            return default

    payload: dict = {}
    before = _innings_snapshot(i)

    try:
        if action == 'RUNS':
            runs = _as_int('runs', 0)
            if runs < 0 or runs > 6:
                raise ValueError('Runs must be 0-6')
            _record_event(i, 'RUNS', {'runs': runs})
            _apply_runs(i, runs)

        elif action == 'WIDE':
            wide_runs = _as_int('wide_runs', 1)
            if wide_runs < 1:
                raise ValueError('Wide runs must be >= 1')
            _record_event(i, 'WIDE', {'runs': wide_runs})
            _apply_wide(i, wide_runs)

        elif action == 'NOBALL':
            bat_runs = _as_int('bat_runs', 0)
            if bat_runs < 0 or bat_runs > 6:
                raise ValueError('Bat runs must be 0-6')
            _record_event(i, 'NOBALL', {'batRuns': bat_runs})
            _apply_no_ball(i, bat_runs)

        elif action == 'BYE':
            runs = _as_int('bye_runs', 1)
            if runs < 0 or runs > 6:
                raise ValueError('Bye runs must be 0-6')
            _record_event(i, 'BYE', {'runs': runs})
            _apply_byes(i, runs, leg_bye=False)

        elif action == 'LEGBYE':
            runs = _as_int('legbye_runs', 1)
            if runs < 0 or runs > 6:
                raise ValueError('Leg bye runs must be 0-6')
            _record_event(i, 'LEGBYE', {'runs': runs})
            _apply_byes(i, runs, leg_bye=True)

        elif action == 'WICKET':
            out_id = _as_int('out_player_id', 0)
            next_id_raw = _as_int('next_batter_id', 0)
            next_id = next_id_raw if next_id_raw else None
            if not out_id:
                raise ValueError('Pick which batter got out')
            _record_event(i, 'WICKET', {'outPlayerId': out_id, 'nextBatterId': next_id})
            _apply_wicket(i, out_id, next_id)

        elif action == 'SWAP':
            _record_event(i, 'SWAP', {})
            _swap_strike(i)
            i.updated_at = datetime.utcnow()

        elif action == 'SET_BOWLER':
            bowler_id = _as_int('bowler_player_id', 0) or None
            _record_event(i, 'SET_BOWLER', {'bowlerId': bowler_id})
            i.bowler_player_id = bowler_id
            i.updated_at = datetime.utcnow()

        elif action == 'END_OVER':
            if int(i.balls or 0) % 6 != 0:
                raise ValueError('Over can only be ended after 6 legal balls')
            bowler_id = _as_int('bowler_player_id', 0) or None
            _record_event(i, 'END_OVER', {'bowlerId': bowler_id})
            _swap_strike(i)
            if bowler_id:
                i.bowler_player_id = bowler_id
            i.updated_at = datetime.utcnow()

        elif action == 'UNDO':
            last = (
                CricketEvent.query
                .filter_by(innings_id=i.id)
                .order_by(CricketEvent.id.desc())
                .first()
            )
            if not last:
                raise ValueError('Nothing to undo')
            snap = json.loads(last.state_before_json or '{}')
            _restore_innings(i, snap)
            if last.kind == 'COMPLETE_MATCH':
                m.status = 'LIVE'
            db.session.delete(last)

        elif action == 'COMPLETE_INNINGS':
            _record_event(i, 'COMPLETE_INNINGS', {})
            i.status = 'COMPLETED'
            i.updated_at = datetime.utcnow()

        elif action == 'COMPLETE_MATCH':
            _record_event(i, 'COMPLETE_MATCH', {})
            i.status = 'COMPLETED'
            m.status = 'COMPLETED'
            i.updated_at = datetime.utcnow()

        else:
            raise ValueError('Unknown action')

        db.session.commit()
        _broadcast_state(i.match_id)

    except Exception as e:
        db.session.rollback()
        # If we had already appended an event but failed afterwards, we don't want the event.
        try:
            if action not in ('UNDO',):
                # Restore in-memory from snapshot as well.
                _restore_innings(i, before)
        except Exception:
            pass
        flash(str(e))

    return redirect(url_for('admin_match', match_id=i.match_id))


@app.route('/overlay/<int:match_id>')
def overlay(match_id: int):
    m = CricketMatch.query.get_or_404(match_id)
    return render_template('overlay.html', match=m)


@app.route('/public/<int:match_id>')
def public(match_id: int):
    m = CricketMatch.query.get_or_404(match_id)
    return render_template('public.html', match=m)


@app.route('/api/match/<int:match_id>/state')
def api_match_state(match_id: int):
    return _match_state(match_id)


if __name__ == '__main__':
    with app.app_context():
        ensure_schema()

    host = os.environ.get('SCOREBOARD_HOST', '127.0.0.1')

    # Supports either env var (SCOREBOARD_PORT) or a positional CLI arg: `python app.py 7050`.
    port_raw = os.environ.get('SCOREBOARD_PORT', '').strip()
    if len(sys.argv) > 1 and str(sys.argv[1]).strip().isdigit():
        port_raw = str(sys.argv[1]).strip()
    port = int(port_raw) if port_raw else 5001

    debug_raw = (os.environ.get('SCOREBOARD_DEBUG', '1') or '').strip().lower()
    debug = debug_raw not in ('0', 'false', 'no', 'off')

    # Important: disable reloader for Socket.IO without a message queue.
    socketio.run(
        app,
        debug=debug,
        allow_unsafe_werkzeug=True,
        host=host,
        port=port,
        use_reloader=False,
    )
