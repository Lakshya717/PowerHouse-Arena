# Auction System — Maintainer Guide

Canonical documentation for `auction_system/`. Read this before changing auction code, templates, or the SQLite schema. The scoreboard app **reads the same database**; breaking auction tables can break live scoring.

| Item | Value |
| --- | --- |
| Entry point | `auction_system/app.py` |
| UI | `auction_system/templates/` |
| Database | `auction_system/instance/auction.db` (SQLite) |
| Uploads | `<repo>/uploads/` (`photos/`, `branding/`) |
| Live protocol | Flask-SocketIO, `async_mode='threading'` |
| Shared consumer | `scoreboard_system/app.py` (read-only Team/Player + extra tables in the same DB) |

---

## 1. Purpose

Live cricket-style player auction for PowerHouse Arena:

- Register players (CSV or manual).
- Create season-scoped teams with a purse and optional captain.
- Run a live auction (auctioneer dashboard + big-screen display).
- Persist bid history and season rosters so later seasons can re-draft the same player pool.

There is **at most one ACTIVE auction** at a time. There is **at most one ACTIVE season** at a time.

---

## 2. Run locally

From the repo root (or `auction_system/`):

```bash
python auction_system/app.py
# or a custom port:
python auction_system/app.py 7000
```

`ensure_schema()` runs on startup: `db.create_all()`, additive SQLite `ALTER TABLE`s, then season bootstrap.

| Environment | Default | Meaning |
| --- | --- | --- |
| `AUCTION_SECRET_KEY` | `supersecretkey` | Flask session secret. Set in production. |
| `AUCTION_ADMIN_PASSWORD` | empty | Flask-Admin login. **Empty = `/admin` is open.** |
| `AUCTION_HOST` | `127.0.0.1` | Bind address. |
| `AUCTION_PORT` | `5000` (or CLI arg) | HTTP/Socket.IO port. |

Operator URLs:

| Path | Role |
| --- | --- |
| `/` | Dashboard (Players / Teams / Auction tabs) |
| `/?tab=auction` | Auctioneer controls |
| `/display` | Big-screen spectator view |
| `/bids` | Bid log (season filter) |
| `/categories` | Category + alias admin |
| `/teams/archived` | Closed/archived team history |
| `/admin` | Flask-Admin CRUD (use as last resort) |

---

## 3. Architecture

```
Browser (dashboard.html / display.html)
        |  HTTP forms + REST
        |  Socket.IO (auction_state, bids, sell, …)
        v
Flask + Flask-SocketIO  (app.py)
        |
        v
SQLite auction.db  <---- also opened by scoreboard_system
        |
        v
uploads/  (photos, branding, CSV dumps)
```

**Source of truth for live UI** is `_auction_payload(auction)`. After any mutation that spectators should see, emit:

```python
socketio.emit('auction_state', _auction_payload(_get_active_auction()))
```

Do not invent a second payload shape. Dashboard, big screen, and `/api/state` all consume this dict.

**Players are global.** Teams, auctions, bids, `SeasonAssignment`, and `SeasonExclusion` rows are **season-scoped**. Closing a season archives teams and resets live player assignment so the same people can be drafted again. Exclusions are not carried into the next season.

---

## 4. Data model

### 4.1 Status vocabularies (do not invent new values without a migration)

**Season.status**

- `ACTIVE` — current draft.
- `CLOSED` — historical; teams stay archived.

**Auction.status**

- `ACTIVE` — currently on the block. Only one row should be ACTIVE.
- `SOLD` — player assigned to `leading_team` at `current_bid`.
- `UNSOLD` — stopped with no sale (player tagged `UNSOLD`).

**Player.auction_tag** (pool membership)

- `PENDING` — not yet auctioned this cycle (default).
- `SOLD` — sold this cycle.
- `UNSOLD` — went unsold; sits in the unsold queue until reset or re-auctioned.

Season absentees are **not** an `auction_tag`. Use `SeasonExclusion` (season-scoped) so history stays on the player and they can return next season.

**Player flags vs tag**

- `is_sold` / `sold_price` / `team_id` are the **live** assignment.
- `is_captain` — pre-assigned; **cannot be auctioned or deleted**.
- `auction_tag` is the **pool** used by `_eligible_players_query`.
- `SeasonExclusion` — out of the active season’s auction pipeline only; does not change tag/assignment.
### 4.2 Tables

```
Season 1—* Team
Season 1—* Auction 1—* Bid
Season 1—* SeasonAssignment (*—* Player, Team)
Season 1—* SeasonExclusion (*—* Player)
Category 1—* CategoryAlias
Player *—1 Team          (live team_id; cleared on season close)
Team.captain_player_id → Player
SiteSettings (singleton id=1)
```

| Model | Role |
| --- | --- |
| `Season` | Draft cycle. `name`, `status`, `started_at`, `ended_at`, `notes`. |
| `Team` | `name`, `acronym`, `budget`, `budget_used`, `is_archived`, `season_id`, `captain_player_id`, `photo_path`. Archived / closed-season teams cannot bid. |
| `Player` | Identity is `roll_no` (unique). Skills: `category`, `batting_hand`, `bowling_hand`, `bowling_style`. Optional `mobile_no`, `photo_path`. Past stats: `performance_profile` (JSON text). |
| `Auction` | One lot: `player_id`, `base_price`, `current_bid`, `min_increment`, `leading_team_id`, `season_id`. |
| `Bid` | Immutable-ish log of a claim/raise. Deleting a bid on an **ACTIVE** auction recomputes `current_bid` / `leading_team_id`. |
| `SeasonAssignment` | Snapshot: player ↔ team for a season (`sold_price`, `is_captain`, `auction_id`). Unique `(season_id, player_id)`. |
| `SeasonExclusion` | Player marked out of a season’s auction pipeline. Unique `(season_id, player_id)`. Optional `note`. Does not alter `auction_tag` / live assignment. |
| `Category` / `CategoryAlias` | Canonical role names + CSV aliases. Matching is via `_category_key` (lowercase, non-alphanumerics stripped). |
| `SiteSettings` | Org logo path. |

Purse remaining is always `budget - budget_used`. `budget_used` only changes on **sell** and **refund**, not on each bid.

### 4.3 Eligibility (who can be brought to auction)

`_eligible_players_query(category, pool)`:

- `is_sold == False` and `team_id is None`
- not a captain
- not in `SeasonExclusion` for the **active** season
- pool `PENDING`: tag is `PENDING` / NULL / `''`
- pool `UNSOLD`: tag is `UNSOLD`

`_pick_next_player_for_auction` (used by Socket `start_random_auction`): **PENDING first**, then UNSOLD; random within the chosen pool. The dashboard **Spin** button is client-side only and does **not** call this event. `start_auction` also rejects excluded players.

---

## 5. Feature catalog

### 5.1 Players

| Feature | How | Notes |
| --- | --- | --- |
| Manual add | `POST /players/add` | Requires roll, name, category. Photo optional. |
| Edit | `POST /players/<id>/update` | Roll must stay unique. Photo replace-only (no clear). |
| Delete | `POST /players/<id>/delete` | Blocked if captain, assigned/sold, or any auction history. |
| Exclude from season | `POST /players/<id>/exclude` | Creates `SeasonExclusion` for the active season. History kept. |
| Include in season | `POST /players/<id>/include` | Removes active-season exclusion. |
| Exclude missing from CSV | `POST /players/exclude-missing-from-csv` | Roster CSV (`ROLL NO:` / `ROLL NO`); excludes DB players absent from the file. Skips sold/captain/assigned. |
| CSV import | `POST /upload` → `process_csv_smartly` | Skips existing roll numbers. May backfill missing photos. |
| Performance import | `POST /players/import-performance` or `scripts/import_season2_leaderboards.py` | Batting + bowling leaderboard CSVs → `Player.performance_profile` (match by normalized name). Upserts one season block. |
| Detail page | `GET /players/<id>` | Identity, past performance grids, auction history. |
| Category / pipeline filter | Dashboard JS | Category + All / In pipeline / Out this season. |
| History API | `GET /api/players/<id>/history` | SeasonAssignment list. |
| Detail API | `GET /api/players/<id>/detail` | Player + performance JSON + auction history (used by live modal). |

#### Performance profile JSON

Stored on `Player.performance_profile` as text. Shape:

```
{
  schemaVersion: 1,
  seasons: [{
    seasonName, teamName?, source?,
    batting?: { title, fields: [{ label, value }] },
    bowling?: { title, fields: [{ label, value }] }
  }]
}
```

Import matches CSV `Player Name` to `Player.name` via `_normalize_player_name` (lowercase, strip punctuation, collapse spaces). Re-import replaces the named season block only.

CLI (repo root):

```
python scripts/import_season2_leaderboards.py
```

Defaults: `data/Season 2/Batting Leaderboard 1847575.csv` and bowling counterpart (folder name only — stats are stored as **Season 1**). Default `season_name` is `Season 1`.

CSV columns are uppercased after `str.strip`. Expected headers:

| Header variants | Use |
| --- | --- |
| `ROLL NO:` / `ROLL NO` | Unique key (required) |
| `NAME:` / `NAME` | Display name |
| `MOBILE NO:` / `MOBILE NO` | Optional |
| `PLAYER ROLE:` / `PLAYER ROLE` | Category; aliases resolved with `create_if_missing=True` |
| Any column containing `SPECIFIC ROLE` | Parsed for Left/Right bat, Left arm bowl, Spin/Pace |
| Any column containing `PHOTO` / `IMAGE` / `PIC` | Photo import |

Photo refs in CSV: local path **inside the repo**, public `http(s)` URL (SSRF-guarded), or Google Drive share URL (`/file/d/<id>/` or `?id=`). HEIC/TIFF/BMP convert to JPEG via Pillow (+ optional `pillow_heif`).

### 5.2 Teams

| Feature | How | Notes |
| --- | --- | --- |
| Create | `POST /teams/add` | Always attached to the **active season**. Default budget `10000`. |
| Captain | Optional `captain_player_id` | Sets `is_captain`, assigns `team_id`, writes SeasonAssignment (`sold_price=0`). Captain cannot be auctioned. |
| Edit | `POST /teams/<id>/update` | Captain swap: old captain loses flag but **keeps team assignment**. Clearing captain only clears the flag. |
| Archive | `POST /teams/<id>/archive` | Leaves bidding; roster kept until Close Season. |
| Unarchive | `POST /teams/<id>/unarchive` | Only if team’s season is still ACTIVE. Closed-season teams stay archived. |
| Delete | `POST /teams/<id>/delete` | Hard delete. Refused if closed season or any SeasonAssignment. Unassigns players, deletes that team’s bids, cancels SOLD auctions led by the team. |
| Refund | `POST /teams/<id>/refund_player/<player_id>` | Admin correction: unassign a **SOLD** (non-captain) player, refund `sold_price` into purse, tag `PENDING`. **Does not** delete auction/bid history. |
| Archived view | `GET /teams/archived` | Prefers SeasonAssignment roster after close; falls back to live `team.players`. |

Dashboard `/` and live payloads show only **non-archived teams of the active season**.

### 5.3 Seasons

| Feature | How | Notes |
| --- | --- | --- |
| Bootstrap | `_bootstrap_seasons()` | If no seasons exist, creates `Season 1` and attaches unscoped teams/auctions/bids + snapshots current assignments. |
| Require active | `_require_active_season()` | Creates a new ACTIVE season if none exist. |
| Close + open next | `POST /seasons/close` | See §8. Dashboard currently posts empty `new_season_name` → auto `Season N`. |
| Season exclusions | `SeasonExclusion` | Absentees for the active draft. **Not** copied into the next season on close — re-run “Exclude missing from CSV” if needed. |

Close-season is blocked while an auction is ACTIVE.

### 5.4 Live auction

| Feature | Mechanism | Behavior |
| --- | --- | --- |
| Bring selected player | Socket `start_auction` | If another auction is ACTIVE, it is **forced UNSOLD**. |
| Random next (server) | Socket `start_random_auction` | PENDING then UNSOLD, optional category. **Not used by current dashboard.** |
| Spin suggest | Dashboard JS | Visual random pick among visible eligible; then operator clicks Bring. |
| Opening bid | Socket `bid_increment` | First claim locks **base price** (no increment). |
| Raise | `bid_increment` | `current_bid + increment`. Increment must be `> 0`. |
| Purse check | Server + optimistic UI | Bid rejected if `new_amount > remaining`. |
| Undo last | `undo_last_bid` / `undo_bid` | Active auction only; **only the latest bid**. Recomputes from remaining bids. |
| Sell | `sell_player` | Requires leading team; deducts purse; tags player SOLD; SeasonAssignment; emits `sold_notice`. |
| Unsold / stop | `mark_unsold` | Auction `UNSOLD`, player tag `UNSOLD`. |
| Reset unsold pool | `POST /players/unsold/reset` | Eligible UNSOLD (unsold, unassigned, non-captain) → `PENDING`. Does not touch SOLD. |

Starting a new lot while one is live **marks the current player UNSOLD**. Dashboard confirms this in the browser.

Bid buttons disable when the next amount exceeds that team’s remaining purse. Optimistic UI updates the current bid immediately; server payload is authoritative.

### 5.5 Big screen (`/display`)

Spectator page. Listens for `auction_state` and `sold_notice`. Shows player, bid, leading team, team purses/rosters. No bidding controls.

- Active player: full batting and bowling tables under the photo (latest past season from `/api/players/<id>/detail`).
- Click active player name/photo or a roster row → full-screen modal loads `GET /api/players/<id>/detail` (performance + auction history). Close via ×, backdrop, or Escape.
- Hover tooltip on roster rows remains as a quick peek.

### 5.6 Bid logs (`/bids`)

- Filter by `?season_id=`. Defaults to active season.
- Delete one bid: `POST /bids/<id>/delete`. Closed-season bids cannot be deleted. If the bid belongs to the ACTIVE auction, state is recomputed.
- Clear: `POST /bids/clear` — **active season only**.

### 5.7 Categories

`/categories` CRUD. Aliases map messy CSV/form strings to a canonical `Category.name`. `_resolve_category` looks up alias key, then category `name_key`, then optionally creates. Cannot delete a category still used by players.

### 5.8 Branding

- Upload org logo: `POST /settings/logo` → `uploads/branding/…`
- Clear: `POST /settings/logo/clear`
- Player/team photos: `_save_optional_photo` → `uploads/photos/…` with timestamped filenames. Non-web formats converted to JPEG.

Served at `GET /uploads/<path:filename>`.

### 5.9 Flask-Admin (`/admin`)

CRUD for Season, SeasonAssignment, SeasonExclusion, Team, Player, Auction, Bid, Category, CategoryAlias, SiteSettings.

Auth: session flag `auction_admin_ok`. If `AUCTION_ADMIN_PASSWORD` is unset, access is open (startup warning). Login: `/admin-auth/login`, logout: `/admin-auth/logout`.

Prefer dashboard flows over Admin for live events. Admin can violate invariants (e.g. two ACTIVE auctions).

---

## 6. HTTP routes

| Method | Path | Handler | Purpose |
| --- | --- | --- | --- |
| GET | `/` | `index` | Dashboard; `?tab=players\|teams\|auction` |
| GET | `/auctioneer` | `auctioneer` | Redirect → `/?tab=auction` |
| GET | `/display` | `display` | Big screen |
| GET | `/uploads/<filename>` | `uploaded_file` | Static uploads |
| GET | `/api/state` | `api_state` | Same JSON as `auction_state` |
| GET | `/api/auction/<id>/bids` | `api_auction_bids` | Full bid list for one auction |
| GET | `/api/players/<id>/history` | `api_player_history` | Cross-season assignments |
| GET | `/api/players/<id>/detail` | `api_player_detail` | Player + performance + history |
| GET | `/players/<id>` | `player_detail` | Admin player detail page |
| POST | `/players/import-performance` | `import_player_performance` | Import batting/bowling CSVs |
| POST | `/settings/logo` | `upload_org_logo` | Org logo |
| POST | `/settings/logo/clear` | `clear_org_logo` | Remove logo |
| GET | `/categories` | `categories_page` | Category UI |
| POST | `/categories/add` | `add_category` | Create category |
| POST | `/categories/<id>/aliases/add` | `add_category_alias` | Add alias |
| POST | `/aliases/<id>/delete` | `delete_category_alias` | Remove alias |
| POST | `/categories/<id>/delete` | `delete_category` | Delete unused category |
| GET/POST | `/teams` | `teams` | Redirect → teams tab |
| GET | `/teams/archived` | `archived_teams` | History view |
| POST | `/teams/add` | `add_team` | Create team |
| POST | `/teams/<id>/update` | `update_team` | Edit team |
| POST | `/teams/<id>/delete` | `delete_team` | Hard delete |
| POST | `/teams/<id>/archive` | `archive_team` | Archive |
| POST | `/teams/<id>/unarchive` | `unarchive_team` | Unarchive |
| POST | `/teams/<id>/refund_player/<pid>` | `refund_player_from_team` | Unsell + refund |
| POST | `/players/add` | `add_player` | Manual player |
| POST | `/players/<id>/update` | `update_player` | Edit player |
| POST | `/players/<id>/delete` | `delete_player` | Delete player |
| POST | `/players/<id>/exclude` | `exclude_player` | Exclude from active-season pipeline |
| POST | `/players/<id>/include` | `include_player` | Clear active-season exclusion |
| POST | `/players/exclude-missing-from-csv` | `exclude_missing_from_csv` | Exclude rolls absent from roster CSV |
| POST | `/players/unsold/reset` | `reset_unsold_players` | UNSOLD → PENDING |
| POST | `/upload` | `upload_file` | CSV import |
| GET | `/bids` | `bids_logs` | Bid log UI |
| POST | `/bids/<id>/delete` | `delete_bid_log` | Delete one bid |
| POST | `/bids/clear` | `clear_bid_logs` | Clear active-season bids |
| POST | `/seasons/close` | `close_season` | Close season + open next |
| GET/POST | `/admin-auth/login` | `admin_login` | Admin password |
| GET | `/admin-auth/logout` | `admin_logout` | Clear admin session |

---

## 7. Socket.IO protocol

All events are global (no rooms). Server → all clients unless noted.

### Client → server

| Event | Payload | Effect |
| --- | --- | --- |
| `start_auction` | `{ playerId, basePrice, minIncrement }` | Start lot. `minIncrement > 0`. Captains / sold / assigned / **season-excluded** rejected. Existing ACTIVE lot → UNSOLD. |
| `start_random_auction` | `{ category?, basePrice, minIncrement }` | Server picks next eligible player. |
| `bid_increment` | `{ teamId, increment }` | Opening: ignore increment, bid = base. Else `current + increment`. Archived teams cannot bid. |
| `undo_last_bid` | (none) | Delete newest bid; recompute. |
| `undo_bid` | `{ bidId }` | Same, but `bidId` must be the newest bid. |
| `sell_player` | (none) | Finalize sale to leading team. |
| `mark_unsold` | (none) | Stop lot as UNSOLD. |

Errors: `emit('error_message', { message })` **to the requesting client only**.

### Server → clients

| Event | When | Payload |
| --- | --- | --- |
| `auction_state` | Connect, and after almost every mutation | See `_auction_payload` |
| `sold_notice` | After successful sell | `{ player: {name, rollNo}, team: {name, acronym}, price }` |
| `error_message` | Validation failure | `{ message }` |

On connect, the server immediately sends `auction_state`.

### `_auction_payload` shape (keep in sync)

```
{
  hasActiveAuction: bool,
  auction: null | {
    id, status, basePrice, currentBid, minIncrement,
    leadingTeam: { id, name, acronym } | null,
    player: { id, name, rollNo, category, auctionTag, battingHand, bowlingHand, bowlingStyle, photoUrl,
              hasPerformance, performanceSummary: { seasonName, teamName, highlights: [{label,value}] } | null },
    bids: [{ id, teamId, teamAcronym, teamName, amount, at }],  // last 60, oldest first
    bidCount
  },
  teams: [{ id, name, acronym, budget, budgetUsed, remaining, isArchived, seasonId, photoUrl,
            captain: { id, name, rollNo } | null,
            players: [{ id, name, rollNo, category, isCaptain, isSold, soldPrice, auctionTag, battingHand, bowlingHand, photoUrl, hasPerformance }] }],
  categories: [str],
  pools: { pending, unsold },
  eligiblePlayers: { pending: [{ id, name, rollNo, category }], unsold: [...] },
  unsoldQueue: eligible unsold (max 50),
  season: { id, name, status } | null
}
```

Dashboard fetches **full** bid history via `/api/auction/<id>/bids` because the payload truncates to 60.

---

## 8. Close-season algorithm (`_close_active_season`)

Must stay atomic (one commit):

1. Reject if an auction is ACTIVE.
2. Snapshot every player currently on this season’s teams into `SeasonAssignment`.
3. Stamp unscoped auctions/bids with this `season_id`.
4. Archive all season teams; clear `captain_player_id`.
5. Reset live players who were on those teams **or** sold **or** captains **or** tagged SOLD: `team_id=None`, `is_sold=False`, `sold_price=0`, `auction_tag=PENDING`, `is_captain=False`.
6. Mark season `CLOSED` + `ended_at`.
7. Insert a new `ACTIVE` season.

After this, operators **create new teams** in the new season. Old teams remain on `/teams/archived` with snapshot rosters. Player identity (`roll_no`, photos, skills) is reused. Prior-season `SeasonExclusion` rows are kept for audit but **do not** apply to the new season — everyone starts eligible until excluded again.

---

## 9. Invariants (do not break)

1. **One ACTIVE auction.** `start_auction` / `start_random_auction` must finalize the previous lot as UNSOLD, never leave two ACTIVE rows.
2. **One ACTIVE season.** Close-season is the only supported way to rotate.
3. **Captains are not auctionable** and not deletable. Keep `is_captain` and `Team.captain_player_id` consistent.
4. **Purse math:** `budget_used` changes only on sell (+) and refund (−). Bids do not reserve purse.
5. **Opening bid = base price.** First `bid_increment` must not add `min_increment`.
6. **Undo only the latest bid** on an ACTIVE auction; then `_recompute_active_auction_from_bids`.
7. **Archived / closed-season teams cannot bid or buy.**
8. **Players are global; teams are seasonal.** Do not attach a new team to a CLOSED season.
9. **SeasonAssignment uniqueness** `(season_id, player_id)` — use `_upsert_season_assignment`.
10. **Live team lists** (`_teams_payload`, dashboard index) = non-archived + active `season_id`.
11. **Schema upgrades are additive SQLite ALTERs** in `ensure_schema()`. Never drop columns in that helper. The `auction_tag` backfill to UNSOLD only runs when the column was *just* added, so “Reset UNSOLD” is not undone on restart.
12. **Scoreboard shares this SQLite file.** Do not rename `team` / `player` tables or required columns (`is_archived`, `is_captain`, `team_id`, `roll_no`).
13. After mutations visible on the big screen, **always** `socketio.emit('auction_state', ...)`.
14. **Do not delete players to skip a season.** Use `SeasonExclusion` for the active season; preserve `Player` + past `SeasonAssignment` / auction history. Exclusions are not copied on close-season.

---

## 10. Schema evolution

`ensure_schema()`:

- `db.create_all()` for new tables.
- Adds missing columns on `team`, `player`, `auction`, `bid` if an older DB is opened.
- Backfills `auction_tag` from `is_sold` and historical UNSOLD auctions (first run only for PENDING inference).
- Calls `_bootstrap_seasons()`.

New columns: add the model field **and** an `ALTER TABLE` in `ensure_schema()` so existing event DBs keep working. Prefer nullable / defaulted columns.

---

## 11. File map

```
auction_system/
  app.py                 # Entire backend (models, HTTP, sockets, CSV, photos, performance import)
  instance/auction.db    # Runtime DB (gitignored typically)
  templates/
    dashboard.html       # Main operator UI + Socket.IO client
    display.html         # Big screen (+ player detail modal)
    player_detail.html   # Admin player detail / past performance
    bids.html            # Bid logs
    categories.html      # Category admin
    archived_teams.html  # Historical teams
    admin_login.html     # Admin password gate
    auctioneer.html      # Legacy; /auctioneer redirects to dashboard
    teams.html, index.html  # Unused leftovers — do not assume they are routed
scripts/
  import_season2_leaderboards.py  # CLI import of batting/bowling CSVs
  pdf_leaderboard_to_csv.py       # CricHeroes PDF → CSV
```

Project-level `uploads/` is shared with the scoreboard.

---

## 12. Known quirks (as of this doc)

- `start_random_auction` is implemented but the live dashboard uses client-side Spin + `start_auction`.
- `PHOTO_DOWNLOAD_MAX_MB` is mentioned in comments; download cap is hardcoded (~50 MB).
- Close-season form sends empty `new_season_name` (auto-named `Season N`).
- Team update that **clears** a captain does not unassign that player from the team.
- Refund / season close do not delete `Auction`/`Bid` rows; they reset live player fields.
- Default `AUCTION_SECRET_KEY` and open admin when password is unset are **dev-only** hazards.
- `auctioneer.html` is leftover; keep `dashboard.html` as the operator client.
- Performance import matches by **name only** (leaderboard CSVs have no roll no); review unmatched names after import.

---

## 13. How to change this system

1. Read this file and the functions you will touch in `app.py`.
2. Preserve payload keys (`budgetUsed`, `rollNo`, camelCase) — the JS clients depend on them.
3. If you add a live field, put it in `_auction_payload` and update both `dashboard.html` and `display.html`.
4. If you add a DB column, update the model, `ensure_schema()`, and check `scoreboard_system/app.py` if it maps that table.
5. Do not run destructive Flask-Admin deletes during a live event.
6. After UI changes, verify: Players tab, Teams tab, Auction tab, `/display`, and `/bids`.
