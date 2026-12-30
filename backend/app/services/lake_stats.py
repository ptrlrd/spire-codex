"""Read-only DuckDB access to the analytics lake.

Every analytics surface serves from here: the community payload and cube,
the entity store and cube, encounter stats, deep item tables, charts, the
leaderboard boards, and the frame. Requires the lake mounted at LAKE_DIR
(default /lake) — built by the ingest box's cycle and delivered by the
artifact bus. Serving reads stored artifacts; only builders touch parquet.
"""

import contextlib
import logging
import os
import threading
from pathlib import Path

from .game_modes import GAME_MODES
from .official_content import official_characters, official_characters_sql

logger = logging.getLogger(__name__)

LAKE_DIR = Path(os.environ.get("LAKE_DIR", "/lake"))
# "serve": /api/runs/community-stats builds its payload from the lake (the
# snapshot stays as automatic fallback for unsupported brackets and errors).

_SERVE_FILES = (
    "runs.parquet",
    "excluded.parquet",
    "floors.parquet",
    "players.parquet",
)


def available(*extra: str) -> bool:
    for name in ("runs.parquet",) + extra:
        if not (LAKE_DIR / name).exists():
            return False
    try:
        import duckdb  # noqa: F401
    except ImportError:
        return False
    return True


_SCRATCH_DB = "build.duckdb"


def _connect(build: bool = False):
    """Serving reads get a small in-memory connection. Ingest-time builds
    attach to the shared scratch database file, so anything materialized
    once per ingest (the pfloors unnest) is visible to every builder's
    connection, with a bigger cap plus a spill directory."""
    import duckdb

    con = duckdb.connect(str(LAKE_DIR / _SCRATCH_DB)) if build else duckdb.connect()
    if build:
        # Tunable so quiet-box runs can burst (LAKE_BUILD_MEMORY=4500MB with
        # the 5g container leaves the observed ~300-500MB native overhead).
        mem = os.environ.get("LAKE_BUILD_MEMORY", "") or "3500MB"
        con.execute(f"SET memory_limit='{mem}'")
        # The shared on-disk scratch keeps one temp dir per process: once any
        # connection has spilled (build.sql does), DuckDB refuses to set it
        # again — even to the same path. First connection wins; later ones
        # inherit it, so a refusal here is fine. The mkdir is load-bearing:
        # the cycle start rmtree's the spill dir, and a standalone stage run
        # that can't spill turns every over-cap sort into an OOM.
        try:
            (LAKE_DIR / "tmp").mkdir(parents=True, exist_ok=True)
            con.execute(f"SET temp_directory='{LAKE_DIR}/tmp'")
        except Exception:
            pass
        con.execute("SET preserve_insertion_order=false")
    else:
        con.execute("SET memory_limit='500MB'")
    # Builds use the container's full 5-core allowance — the cgroup CPU
    # weight already makes the ingest yield to serving, so a lower thread
    # count here was a second, redundant brake. Serving reads stay at 2.
    con.execute("SET threads=5" if build else "SET threads=2")
    return con


# ── Serve mode: the full community-stats payload from the lake ────────────────

_PAYLOAD_TTL_SECONDS = 60.0
_payload_cache: dict[str, tuple[float, dict]] = {}

SHORT_ABANDON_MAX_FLOOR = 5


def _unlisted_runs_sql(lake) -> str:
    """Runs no surface counts: hidden or deleted runs and runs carrying
    modded content (any seat's character, card or relic that is in no
    official catalog; build_lake.py writes modded.parquet)."""
    sql = f"SELECT run_hash FROM read_parquet('{lake}/excluded.parquet')"
    if (Path(lake) / "modded.parquet").exists():
        sql += f"""
  UNION ALL
  SELECT run_hash FROM read_parquet('{lake}/modded.parquet')"""
    return f"({sql})"


def _excluded_runs_sql(lake) -> str:
    """Runs every stat leaves out: the unlisted runs plus runs abandoned by
    floor 5 (Neow rerolls and quick restarts that were never really
    played). Headline totals keep those abandons and read
    _unlisted_runs_sql instead."""
    sql = _unlisted_runs_sql(lake)[1:-1]
    if (Path(lake) / "run_scalars.parquet").exists():
        sql += f"""
  UNION ALL
  SELECT r.run_hash FROM read_parquet('{lake}/runs.parquet') r
  JOIN read_parquet('{lake}/run_scalars.parquet') s USING (run_hash)
  WHERE coalesce(try_cast(r.was_abandoned AS BOOLEAN), false)
    AND s.floors_reached <= {SHORT_ABANDON_MAX_FLOOR}"""
    return f"({sql})"


def _eligible_sql(lake) -> str:
    return _ELIGIBLE_SQL.format(
        lake=lake,
        excluded=_excluded_runs_sql(lake),
        official=official_characters_sql(),
    )


MODE_MAX_ASCENSION = {"blitz": 5}
DEFAULT_MAX_ASCENSION = 10


def _top_ascension_sql() -> str:
    """True for a run at the highest ascension its mode has, the tier the
    a10 bracket and the win rate bands are built on."""
    cases = " ".join(
        f"WHEN '{mode}' THEN {level}" for mode, level in MODE_MAX_ASCENSION.items()
    )
    return (
        "coalesce(e.ascension, 0) = (CASE lower(coalesce(e.game_mode, 'standard')) "
        f"{cases} ELSE {DEFAULT_MAX_ASCENSION} END)"
    )


def _cells_sql(lake) -> str:
    return _CELLS_SQL.format(
        lake=lake,
        excluded=_excluded_runs_sql(lake),
        top_ascension=_top_ascension_sql(),
    )


def _headline_eligible_sql(lake) -> str:
    """The eligible view for headline totals: every official run that is not
    hidden, deleted or modded (_unlisted_runs_sql). Runs abandoned by floor
    5 stay in and count as abandons; only the stats leave them out. The home
    page totals and the community cube's totals both read this."""
    return _ELIGIBLE_SQL.format(
        lake=lake,
        excluded=_unlisted_runs_sql(lake),
        official=official_characters_sql(),
    )


def _headline_cell_rows(lake) -> list[tuple]:
    """(cell, character, ascension, runs, wins, abandoned) over the headline
    runs. Its own connection, so the views never shadow the build session's
    cells table; the win rate bands stay the ones the stats use."""
    con = _connect()
    try:
        con.execute(_headline_eligible_sql(lake))
        con.execute(_cells_sql(lake))
        return con.execute(
            "SELECT cell, lower(character), coalesce(ascension, 0)::INT, count(*),"
            " count(*) FILTER (win), count(*) FILTER (coalesce(was_abandoned, false))"
            " FROM cells GROUP BY 1, 2, 3"
        ).fetchall()
    finally:
        con.close()


_ELIGIBLE_SQL = """
CREATE OR REPLACE TEMP VIEW eligible AS
SELECT r.*
FROM read_parquet('{lake}/runs.parquet') r
ANTI JOIN {excluded} x ON r.run_hash = x.run_hash
WHERE r.ascension BETWEEN 0 AND 10
  AND r.character IN {official}
"""

_PFLOORS_SQL = """
CREATE OR REPLACE TEMP VIEW pfloors AS
-- p keeps ONLY the struct fields the payload queries read: carrying the
-- whole player struct (card ids, upgraded_cards, ...) made every scan and
-- the hp window sort pay for bytes nobody consumed. card_choices collapses
-- to its was_picked bools (picks_list) -- the one field anything reads.
SELECT f.run_hash, f.act, f.floor_idx,
  struct_pack(
    player_id := ps.u.player_id,
    ancient_choice := ps.u.ancient_choice,
    cards_removed := ps.u.cards_removed
  ) AS p,
  [coalesce(c.was_picked, false) FOR c IN ps.u.card_choices] AS picks_list,
  e.win, lower(e.character) AS run_char, e.cell,
  len(list_filter(f.room_models, m -> m LIKE '%THIEVING_HOPPER%')) > 0 AS hopper_floor
FROM read_parquet('{lake}/floors.parquet') f
JOIN cells e ON f.run_hash = e.run_hash,
LATERAL (SELECT unnest(f.players) AS u) ps
"""

_PID_CHAR_SQL = """
CREATE OR REPLACE TEMP VIEW pid_char AS
SELECT run_hash, player_id, lower(character) AS character
FROM read_parquet('{lake}/players.parquet')
WHERE player_id IS NOT NULL AND character <> ''
"""


def _cells_table_exists(con) -> bool:
    return bool(
        con.execute(
            "SELECT count(*) FROM duckdb_tables() WHERE table_name = 'cells'"
        ).fetchone()[0]
    )


def _ensure_cells(con, lake: str) -> None:
    """The cells view, unless the build session already materialized it as
    a real table -- every builder re-expanded the view (runs scan + the
    user_wr aggregation) per query before this."""
    if not _cells_table_exists(con):
        con.execute(_cells_sql(lake))


def _pfloors_table_exists(con) -> bool:
    return bool(
        con.execute(
            "SELECT count(*) FROM duckdb_tables() WHERE table_name = 'pfloors'"
        ).fetchone()[0]
    )


def _prepare_sources(con, lake: str) -> None:
    """Views every builder needs. pfloors is only created as a per-session
    view when no materialized table exists in the scratch database -- the
    session prepared by the ingest materializes it once and every later
    connection reuses it instead of re-unnesting 45M player-floor rows."""
    con.execute(_eligible_sql(lake))
    _ensure_cells(con, lake)
    con.execute(_PID_CHAR_SQL.format(lake=lake))
    if not _pfloors_table_exists(con):
        con.execute(_PFLOORS_SQL.format(lake=lake))


def prepare_build_session():
    """Ingest-time: materialize the shared pfloors unnest once. Returns the
    connection; pair it with cleanup_build_session() when the stores are
    done."""
    con = _connect(build=True)
    lake = str(LAKE_DIR)
    con.execute(_eligible_sql(lake))
    con.execute("DROP TABLE IF EXISTS cells")
    con.execute(_cells_sql(lake))
    con.execute("CREATE TABLE cells_mat AS SELECT * FROM cells")
    con.execute("DROP VIEW cells")
    con.execute("ALTER TABLE cells_mat RENAME TO cells")
    _drop_floor_curves(con)
    _ensure_floor_curves(con)
    con.execute("DROP TABLE IF EXISTS pfloors")
    body = _PFLOORS_SQL.format(lake=lake).replace(
        "CREATE OR REPLACE TEMP VIEW pfloors AS", "CREATE TABLE pfloors AS", 1
    )
    con.execute(body)
    n = con.execute("SELECT count(*) FROM pfloors").fetchone()[0]
    logger.info("build session prepared: pfloors materialized (%d rows)", n)
    return con


def cleanup_build_session(con=None) -> None:
    own = con is None
    if own:
        con = _connect(build=True)
    try:
        con.execute("DROP TABLE IF EXISTS pfloors")
        con.execute("DROP TABLE IF EXISTS cells")
        _drop_floor_curves(con)
        con.execute("DROP TABLE IF EXISTS relic_choice_rows")
    finally:
        if own:
            con.close()


_PAYLOAD_PATH_NAME = "community_payload.json"
_CUBE_PATH_NAME = "community_cube.json.gz"

# Finest-grain bracket cells: game mode x player count x A10 x winrate band.
# Every eligible run lands in exactly one cell, so any bracket combination
# folds from cell sums -- the lattice the snapshot could never materialize.
_CELLS_SQL = """
CREATE OR REPLACE TEMP VIEW user_wr AS
SELECT lower(username) AS uname, count(*) FILTER (win) * 1.0 / count(*) AS wr
FROM read_parquet('{lake}/runs.parquet') r
ANTI JOIN {excluded} x ON r.run_hash = x.run_hash
WHERE username IS NOT NULL AND username <> ''
GROUP BY 1 HAVING count(*) >= 5;
CREATE OR REPLACE TEMP VIEW cells AS
SELECT e.*,
  lower(coalesce(e.game_mode, 'standard')) || '|' ||
  least(coalesce(e.player_count, 1), 4)::VARCHAR || '|' ||
  ({top_ascension})::INT::VARCHAR || '|' ||
  (CASE WHEN {top_ascension} AND u.wr > 0.75 THEN 3
        WHEN {top_ascension} AND u.wr > 0.50 THEN 2
        WHEN {top_ascension} AND u.wr > 0.30 THEN 1
        ELSE 0 END)::VARCHAR || '|' ||
  coalesce(trim(e.build_id), '') AS cell
FROM eligible e
LEFT JOIN user_wr u ON lower(e.username) = u.uname
"""

# Entity membership is SEAT-set, not per-copy: DISTINCT (run, seat, entity)
# — a deck with 5 Strikes is ONE pick for that seat, so win rate stays "win
# rate when X is in your deck", and a 4P run is four seats so co-op
# inclusion rates divide by seats, not runs. The character is the seat's own.
_MEMBERSHIP_SQL = """
SELECT m.{col}, coalesce(upper(m.character), e.character, ''),
  count(*), count(*) FILTER (e.win),
  max(e.submitted_at), arg_max(m.run_hash, e.submitted_at)
FROM (
  SELECT DISTINCT run_hash, player_idx, {col}, character
  FROM {source}
  WHERE {col} IS NOT NULL AND {col} <> ''{where}
) m
JOIN eligible e ON m.run_hash = e.run_hash
GROUP BY 1, 2
"""

# Floor-adjusted expectations for the lift metric. A seat that acquired an
# entity at absolute floor f is compared with P(win | the run reached f):
# the player's own leave-one-out rate over their other eligible runs with
# the same A10 flag that reached f (five or more), else the community curve
# for that A10 flag. Without the floor condition every entity looked good,
# because holding anything means having lived long enough to find it.
_RUN_DEPTH_SQL = """
CREATE TABLE IF NOT EXISTS run_depth AS
SELECT e.run_hash, lower(nullif(e.username, '')) AS uname,
  {top_ascension} AS a10, e.win,
  coalesce(f.n, 0)::INT AS floors_reached
FROM eligible e
LEFT JOIN (
  SELECT run_hash, count(*) AS n FROM read_parquet('{lake}/floors.parquet')
  GROUP BY 1
) f ON e.run_hash = f.run_hash
"""

_FLOOR_CURVE_SQL = """
CREATE TABLE IF NOT EXISTS floor_curve AS
SELECT r.uname, r.a10, g.f AS floor, count(*) AS n, count(*) FILTER (r.win) AS w
FROM run_depth r,
LATERAL (SELECT unnest(generate_series(0, r.floors_reached)) AS f) g
WHERE r.uname IS NOT NULL
GROUP BY 1, 2, 3
"""

_FLOOR_CURVE_ALL_SQL = """
CREATE TABLE IF NOT EXISTS floor_curve_all AS
SELECT r.a10, g.f AS floor, count(*) AS n, count(*) FILTER (r.win) AS w
FROM run_depth r,
LATERAL (SELECT unnest(generate_series(0, r.floors_reached)) AS f) g
GROUP BY 1, 2
"""

# Joins and the expectation expression for a row keyed by {run} (a run
# hash column) acquiring at floor {floor}; the floor is clamped to the
# run's depth so the leave-one-out subtraction always has the run inside
# the curve bucket it reads.
_EXP_JOIN = """
JOIN run_depth d ON {run} = d.run_hash
LEFT JOIN floor_curve uc ON uc.uname = d.uname AND uc.a10 = d.a10
  AND uc.floor = least(greatest(coalesce({floor}, 1), 0), d.floors_reached)
LEFT JOIN floor_curve_all ca ON ca.a10 = d.a10
  AND ca.floor = least(greatest(coalesce({floor}, 1), 0), d.floors_reached)
"""
_EXP_EXPR = """
CASE WHEN uc.n - 1 >= 5 THEN (uc.w - d.win::INT) * 1.0 / (uc.n - 1)
     WHEN ca.n - 1 >= 1 THEN (ca.w - d.win::INT) * 1.0 / (ca.n - 1) END
"""


def _ensure_floor_curves(con) -> None:
    lake = str(LAKE_DIR)
    con.execute(_eligible_sql(lake))
    con.execute(_RUN_DEPTH_SQL.format(lake=lake, top_ascension=_top_ascension_sql()))
    con.execute(_FLOOR_CURVE_SQL)
    con.execute(_FLOOR_CURVE_ALL_SQL)


def _drop_floor_curves(con) -> None:
    for t in (
        "floor_curve",
        "floor_curve_all",
        "run_depth",
        "potion_seats",
    ):
        con.execute(f"DROP TABLE IF EXISTS {t}")


def _exp_sql(run: str, floor: str) -> tuple[str, str]:
    """(join clause, expectation expression) for a query whose row is the
    run column `run` acquiring at the floor expression `floor`."""
    return _EXP_JOIN.format(run=run, floor=floor), _EXP_EXPR


# Five counters per (cell, entity): seats, wins, seats with an expectation,
# wins among those, and the summed expectation -- lift's inputs ride along.
# {floor_col} is the seat's acquisition floor (min over copies).
_CUBE_MEMBERSHIP_SQL = """
SELECT c.cell, x.{col}, coalesce(upper(x.character), c.character, ''),
  count(*), count(*) FILTER (c.win),
  count(x.exp), count(*) FILTER (c.win AND x.exp IS NOT NULL),
  round(coalesce(sum(x.exp), 0), 3)
FROM (
  SELECT m.run_hash, m.player_idx, m.{col}, m.character, {exp_expr} AS exp
  FROM (
    SELECT run_hash, player_idx, {col}, character, {floor_col} AS f
    FROM {source}
    WHERE {col} IS NOT NULL AND {col} <> ''{where}
    GROUP BY 1, 2, 3, 4
  ) m
  {exp_join}
) x
JOIN cells c ON x.run_hash = c.run_hash
GROUP BY 1, 2, 3
"""

_CUBE_RUNS_SQL = """
SELECT c.cell, count(*), count(*) FILTER (c.win),
  sum(coalesce(n.np, c.player_count, 1))
FROM cells c
LEFT JOIN (
  SELECT run_hash, count(*) AS np
  FROM read_parquet('{lake}/players.parquet') GROUP BY 1
) n ON c.run_hash = n.run_hash
GROUP BY 1
"""

_CUBE_SHOPS_SQL = """
SELECT c.cell, x.entity_type, x.id,
  count(*), count(*) FILTER (x.bought),
  count(*) FILTER (x.bought AND c.win),
  count(x.exp) FILTER (x.bought),
  count(*) FILTER (x.bought AND c.win AND x.exp IS NOT NULL),
  round(coalesce(sum(x.exp) FILTER (x.bought), 0), 3)
FROM (
  SELECT s.run_hash, s.entity_type, s.id, s.bought, {exp_expr} AS exp
  FROM read_parquet('{lake}/shop_items.parquet') s
  {exp_join}
  WHERE s.id IS NOT NULL AND s.id <> ''
) x
JOIN cells c ON x.run_hash = c.run_hash
GROUP BY 1, 2, 3
"""


def _event_choices_src(lake) -> str:
    """event_choices, with The Future of Potions keyed by the rarity of the
    potion the seat discarded on that floor (POTION_COMMON, POTION_RARE...).
    The run file's Rarity variable is display text in the player's language,
    the discarded potion id is not."""
    plain = f"read_parquet('{lake}/event_choices.parquet')"
    if not (Path(lake) / "potion_events.parquet").exists():
        return plain
    from .community_stats import RARITY_SPLIT_EVENTS, _potion_rarities

    pairs = sorted(_potion_rarities().items())
    if not pairs:
        return plain
    values = ", ".join(f"('{pid}', '{rar}')" for pid, rar in pairs)
    events = ", ".join(f"'{e}'" for e in RARITY_SPLIT_EVENTS)
    return f"""(
  SELECT run_hash, floor, player_idx, event, option FROM {plain}
  WHERE event NOT IN ({events})
  UNION ALL
  SELECT v.run_hash, v.floor, v.player_idx, v.event,
    CASE WHEN r.rarity IS NOT NULL THEN v.option || '_' || r.rarity
      ELSE v.option END AS option
  FROM (SELECT * FROM {plain} WHERE event IN ({events})) v
  LEFT JOIN (
    SELECT run_hash, floor::BIGINT AS floor, player_idx,
      any_value(potion) AS potion
    FROM read_parquet('{lake}/potion_events.parquet')
    WHERE kind = 'discarded'
    GROUP BY 1, 2, 3
  ) d ON d.run_hash = v.run_hash AND d.floor = v.floor
    AND d.player_idx = v.player_idx
  LEFT JOIN (VALUES {values}) r(potion, rarity) ON r.potion = d.potion
)"""


_CUBE_EVENTS_SQL = """
SELECT x.cell, x.event, x.option,
  count(*), count(*) FILTER (x.win),
  count(x.exp), count(*) FILTER (x.win AND x.exp IS NOT NULL),
  round(coalesce(sum(x.exp), 0), 3)
FROM (
  SELECT c.cell, c.win, c.event, c.option, {exp_expr} AS exp
  FROM (
    SELECT v.run_hash, e.cell, e.win, v.event, v.option, v.floor
    FROM {events_src} v
    JOIN cells e ON v.run_hash = e.run_hash
  ) c
  {exp_join}
) x
GROUP BY 1, 2, 3
"""

# Potion seats: a seat obtained a potion if it held it at the end, used it
# or discarded it; the earliest use/discard floor stands in for the pickup
# floor (unknown), else floor 1. Lakes built before potion_events.parquet
# existed fall back to the end-of-run belt alone.
_POTION_SEATS_SQL = """
CREATE TABLE IF NOT EXISTS potion_seats AS
SELECT s.run_hash, s.player_idx, s.potion,
  coalesce(any_value(s.character), any_value(p.character)) AS character,
  coalesce(min(s.floor), 1) AS f
FROM (
  SELECT run_hash, player_idx, potion, character, NULL::BIGINT AS floor
  FROM read_parquet('{lake}/potions.parquet')
  WHERE potion IS NOT NULL AND potion <> ''
  {events}
) s
LEFT JOIN read_parquet('{lake}/players.parquet') p
  ON s.run_hash = p.run_hash AND s.player_idx = p.player_idx
GROUP BY 1, 2, 3
"""
_POTION_EVENT_ROWS = """
  UNION ALL
  SELECT run_hash, player_idx, potion, NULL::VARCHAR, floor
  FROM read_parquet('{lake}/potion_events.parquet')
  WHERE potion IS NOT NULL AND potion <> ''
"""

_POTION_USED_SEATS = """
  SELECT DISTINCT run_hash, player_idx, potion
  FROM read_parquet('{lake}/potion_events.parquet')
  WHERE kind = 'used' AND potion IS NOT NULL AND potion <> ''
"""
_POTION_USED_SEATS_LEGACY = """
  SELECT DISTINCT run_hash, player_idx, potion
  FROM read_parquet('{lake}/potions.parquet')
  WHERE potion IS NOT NULL AND potion <> '' AND coalesce(was_used, false)
"""

_POTION_USED_SQL = """
SELECT u.potion, count(*)
FROM ({used}) u
JOIN eligible e ON u.run_hash = e.run_hash
GROUP BY 1
"""

_CUBE_POTION_USED_SQL = """
SELECT c.cell, u.potion, count(*)
FROM ({used}) u
JOIN cells c ON u.run_hash = c.run_hash
GROUP BY 1, 2
"""

# Seats whose relic left before run end and never came back: the removed
# rows of relics.parquet, one per (run, seat, relic).
_CUBE_RELIC_REMOVED_SQL = """
SELECT c.cell, m.relic, count(*)
FROM (
  SELECT DISTINCT run_hash, player_idx, relic
  FROM read_parquet('{lake}/relics.parquet')
  WHERE coalesce(removed, false)
) m
JOIN cells c ON m.run_hash = c.run_hash
GROUP BY 1, 2
"""


# Seats holding a base copy and seats holding an upgraded copy of each card,
# per cell. A seat with both counts on both sides.
_CUBE_CARD_LEVELS_SQL = """
SELECT c.cell, m.card,
  count(*) FILTER (NOT m.upgraded),
  count(*) FILTER (NOT m.upgraded AND c.win),
  count(*) FILTER (m.upgraded),
  count(*) FILTER (m.upgraded AND c.win)
FROM (
  SELECT DISTINCT run_hash, player_idx, card,
    coalesce(upgrade_level, 0) > 0 AS upgraded
  FROM read_parquet('{lake}/deck.parquet')
  WHERE card IS NOT NULL AND card <> ''
) m
JOIN cells c ON m.run_hash = c.run_hash
GROUP BY 1, 2
"""


def _potion_events_available() -> bool:
    return (LAKE_DIR / "potion_events.parquet").exists()


def _ensure_potion_seats(con) -> None:
    lake = str(LAKE_DIR)
    events = _POTION_EVENT_ROWS.format(lake=lake) if _potion_events_available() else ""
    con.execute(_POTION_SEATS_SQL.format(lake=lake, events=events))


def _potion_used_rows() -> str:
    tpl = (
        _POTION_USED_SEATS if _potion_events_available() else _POTION_USED_SEATS_LEGACY
    )
    return tpl.format(lake=LAKE_DIR)


_CUBE_REST_SQL = """
WITH choices AS (
  SELECT r.run_hash, e.cell, r.choice, e.win, r.ref_hp, r.ref_mx, r.floor
  FROM read_parquet('{lake}/rest_choices.parquet') r
  JOIN cells e ON r.run_hash = e.run_hash
),
scored AS (
  SELECT c.*, {exp_expr} AS exp FROM choices c
  {exp_join}
)
SELECT cell, choice, count(*), count(*) FILTER (win),
  count(*) FILTER (ref_mx > 0 AND ref_hp IS NOT NULL AND ref_hp * 2 < ref_mx),
  count(exp), count(*) FILTER (win AND exp IS NOT NULL),
  round(coalesce(sum(exp), 0), 3)
FROM scored
GROUP BY 1, 2
"""

_WAX_ONLY = " AND coalesce(is_wax, false)"
_NO_WAX = " AND NOT coalesce(is_wax, false)"


def _relics_have_column(con, col: str) -> bool:
    try:
        cols = [
            d[0]
            for d in con.execute(
                f"SELECT * FROM read_parquet('{LAKE_DIR}/relics.parquet') LIMIT 0"
            ).description
        ]
    except Exception:
        return False
    return col in cols


def _relics_have_wax(con) -> bool:
    return _relics_have_column(con, "is_wax")


def _relics_have_removed(con) -> bool:
    return _relics_have_column(con, "removed")


def _membership_where(table: str, con, wax: bool = False) -> str:
    """The wax guard for the relics table: base rows drop wax copies and the
    wax section keeps only them. Empty for other tables or a lake built
    before the flag existed."""
    if table != "relics" or not _relics_have_wax(con):
        return "" if not wax else " AND false"
    return _WAX_ONLY if wax else _NO_WAX


# (entity type, parquet table, id column, the seat's acquisition floor).
# Potions carry no pickup floor, so their expectation is the floor-1 curve.
_CUBE_TABLES = (
    ("cards", "deck", "card", "min(coalesce(floor_added, 0))"),
    ("relics", "relics", "relic", "min(coalesce(floor_added, 1))"),
    ("potions", "potion_seats", "potion", "min(f)"),
)


def _source(table: str) -> str:
    """The FROM target for a membership table: a scratch table for the
    potion seats, a parquet file for everything else."""
    if table == "potion_seats":
        return table
    return f"read_parquet('{LAKE_DIR}/{table}.parquet')"


def _cube_membership_sql(col: str, table: str, floor_col: str, where: str) -> str:
    """One cell-level membership aggregation over `table`. `floor_col` is
    each seat's acquisition floor feeding the lift expectation; a NULL
    floor (a relic removed mid-run whose pickup floor no picked
    relic_choices row records) reads the floor-1 curve, like potions."""
    exp_join, exp_expr = _exp_sql("m.run_hash", "m.f")
    return _CUBE_MEMBERSHIP_SQL.format(
        col=col,
        source=_source(table),
        where=where,
        floor_col=floor_col,
        exp_join=exp_join,
        exp_expr=exp_expr,
    )


_MODE_KEYS = frozenset(GAME_MODES)
_PLAYER_KEYS = {"solo": "1", "2p": "2", "3p": "3", "4p": "4"}
_SKILL_KEYS = {"a10": 0, "wr30": 1, "wr50": 2, "wr75": 3}

_cube_cache: tuple[float, dict, dict] | None = None
_community_lock = threading.Lock()
_community_cube_lock = threading.Lock()


_VERSION_RE = None


def _parse_lake_bracket(bracket: str | None):
    """(mode, player, skill, version) slots, all-None for the plain payload,
    or None when any part is outside the cube's axes -- those fall back to
    the snapshot path."""
    global _VERSION_RE
    if _VERSION_RE is None:
        import re

        _VERSION_RE = re.compile(r"v\d+(\.\d+)*(-rc\.\d+)?")
    if bracket in (None, "", "all"):
        return (None, None, None, None)
    mode = player = skill = version = None
    for part in bracket.split(":"):
        if part == "all" or part == "":
            continue
        if part in _MODE_KEYS and mode is None:
            mode = part
        elif part in _PLAYER_KEYS and player is None:
            player = _PLAYER_KEYS[part]
        elif part in _SKILL_KEYS and skill is None:
            skill = _SKILL_KEYS[part]
        elif _VERSION_RE.fullmatch(part) and version is None:
            version = part
        else:
            return None
    return (mode, player, skill, version)


_CHARACTER_KEYS = frozenset(c.lower() for c in official_characters())


def _split_character(bracket: str | None) -> tuple[str | None, str | None]:
    """Peel a character token ("solo:a10:ironclad") off a bracket: the
    community cube carries the run's character as a sixth cell part."""
    if not bracket:
        return bracket, None
    parts = bracket.split(":")
    chars = [p for p in parts if p in _CHARACTER_KEYS]
    if len(chars) > 1:
        return None, None
    if not chars:
        return bracket, None
    rest = ":".join(p for p in parts if p not in _CHARACTER_KEYS)
    return rest or "all", chars[0]


def community_payload(bracket: str | None = None) -> dict | None:
    """Community-stats payload from the ingest-built store: the plain
    payload file for the all bracket, or any mode x players x skill x
    version combination folded from the cube. None (snapshot fallback)
    for unknown keys, missing stores, or any error. Serving never builds
    from parquet inline."""
    try:
        bracket, character = _split_character(bracket)
        parsed = _parse_lake_bracket(bracket)
        if parsed is None:
            return None
        import json

        mode, player, skill, version = parsed
        if parsed == (None, None, None, None) and character is None:
            path = LAKE_DIR / _PAYLOAD_PATH_NAME
            if not path.exists():
                return None
            mtime = path.stat().st_mtime
            hit = _payload_cache.get("all")
            if hit and hit[0] == mtime:
                return hit[1]
            if not _community_lock.acquire(blocking=not hit):
                return hit[1]
            try:
                hit = _payload_cache.get("all")
                if hit and hit[0] == mtime:
                    return hit[1]
                payload = json.loads(path.read_text())
                _payload_cache["all"] = (mtime, payload)
                return payload
            finally:
                _community_lock.release()

        import gzip

        global _cube_cache
        path = LAKE_DIR / _CUBE_PATH_NAME
        if not path.exists():
            return None
        mtime = path.stat().st_mtime
        hit = _cube_cache
        if not hit or hit[0] != mtime:
            if _community_cube_lock.acquire(blocking=not hit):
                try:
                    if not _cube_cache or _cube_cache[0] != mtime:
                        with gzip.open(path, "rt", encoding="utf-8") as f:
                            _cube_cache = (mtime, json.load(f), {})
                finally:
                    _community_cube_lock.release()
            hit = _cube_cache
        _, raw, folded = hit
        ckey = f"{mode}|{player}|{skill}|{version}|{character}"
        hit = folded.get(ckey)
        if hit is not None:
            return hit
        accs = []
        for cell_id, acc_raw in (raw.get("cells") or {}).items():
            parts = cell_id.split("|")
            if len(parts) == 4 and version is not None:
                return None
            if character is not None and (len(parts) < 6 or parts[5] != character):
                if len(parts) < 6:
                    return None
                continue
            m, pc, a10, band = parts[:4]
            ver = parts[4] if len(parts) > 4 else ""
            if mode is not None and m != mode:
                continue
            if player is not None and pc != player:
                continue
            if skill is not None:
                if a10 != "1":
                    continue
                if skill > 0 and int(band) < skill:
                    continue
            if version is not None and ver != version:
                continue
            accs.append(_scope_records(cell_id, _acc_from_json(acc_raw), mode))
        from . import community_stats as cs

        payload = cs._finalize_one(_merge_accs(accs), version=version)
        payload["data_through"] = raw.get("data_through")
        folded[ckey] = payload
        return payload
    except Exception:
        logger.warning(
            "lake community payload failed; snapshot fallback", exc_info=True
        )
        return None


def build_and_store_payload() -> dict | None:
    """Build the community cube from the lake, store it gzipped beside the
    parquet, and store the folded all-bracket payload as plain JSON for the
    fast path. Ingest-time only."""
    if not available(*_SERVE_FILES[1:]):
        logger.info("lake payload build skipped: lake incomplete")
        return None
    import gzip
    import json

    from . import community_stats as cs

    cube = _build_community_cube()
    con = _connect()
    try:
        data_through = str(
            con.execute(
                f"SELECT max(submitted_at) FROM read_parquet('{LAKE_DIR}/runs.parquet')"
            ).fetchone()[0]
        )
    finally:
        con.close()

    payload = cs._finalize_one(
        _merge_accs([_scope_records(k, a, None) for k, a in cube.items()])
    )
    payload["data_through"] = data_through
    tmp = LAKE_DIR / (_PAYLOAD_PATH_NAME + ".tmp")
    tmp.write_text(json.dumps(payload, separators=(",", ":")))
    tmp.replace(LAKE_DIR / _PAYLOAD_PATH_NAME)

    cube_doc = {
        "data_through": data_through,
        "cells": {k: _acc_to_json(a) for k, a in cube.items()},
    }
    tmp = LAKE_DIR / (_CUBE_PATH_NAME + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=6) as f:
        json.dump(cube_doc, f, separators=(",", ":"))
    tmp.replace(LAKE_DIR / _CUBE_PATH_NAME)
    logger.info(
        "lake community stores written: payload %d bytes, cube %d cells / %d bytes",
        (LAKE_DIR / _PAYLOAD_PATH_NAME).stat().st_size,
        len(cube),
        (LAKE_DIR / _CUBE_PATH_NAME).stat().st_size,
    )
    return payload


RECORD_MODES = ("standard", "blitz", "dread")
_RECORD_KEYS = ("fastest_win", "longest_run", "biggest_deck")


def _records_sql(lake) -> str:
    """Fastest win, longest run and biggest deck per cell, from the modes
    that play by fixed rules. Daily and custom runs carry modifiers that
    would hold a record forever."""
    modes = ", ".join(f"'{m}'" for m in RECORD_MODES)
    return (
        "WITH rr AS (SELECT * FROM cells"
        f" WHERE lower(game_mode) IN ({modes})"
        " AND NOT has_modifiers)"
        " SELECT cell, lower(rr.character),"
        " min(run_time) FILTER (win AND run_time > 0),"
        " arg_min(rr.run_hash, run_time) FILTER (win AND run_time > 0),"
        " max(run_time) FILTER (run_time > 0),"
        " arg_max(rr.run_hash, run_time) FILTER (run_time > 0),"
        " max(p.deck_size), arg_max(p.run_hash, p.deck_size)"
        f" FROM rr LEFT JOIN read_parquet('{lake}/players.parquet') p"
        " ON rr.run_hash = p.run_hash GROUP BY 1, 2"
    )


def _scope_records(cell_id: str, acc: dict, mode: str | None) -> dict:
    """A bracket that spans every mode keeps only the standard records, so a
    short Blitz win never becomes the all-modes fastest win. A bracket that
    names a mode shows that mode's own."""
    if mode is not None or cell_id.split("|", 1)[0] == "standard":
        return acc
    return {**acc, **{key: None for key in _RECORD_KEYS}}


def _acc_to_json(acc: dict) -> dict:
    out = dict(acc)
    out["map_danger"] = {
        f"{a}|{t}": v for (a, t), v in (acc.get("map_danger") or {}).items()
    }
    return out


def _acc_from_json(raw: dict) -> dict:
    acc = dict(raw)
    acc["map_danger"] = {
        (int(k.split("|", 1)[0]), k.split("|", 1)[1]): v
        for k, v in (raw.get("map_danger") or {}).items()
    }
    acc["by_ascension"] = {
        int(k): v for k, v in (raw.get("by_ascension") or {}).items()
    }
    acc["floors"] = {int(k): v for k, v in (raw.get("floors") or {}).items()}
    acc["char_asc"] = {
        c: {int(a): v for a, v in per.items()}
        for c, per in (raw.get("char_asc") or {}).items()
    }
    return acc


def _merge_accs(cells: list[dict]) -> dict:
    """Fold cell accumulators into one, mirroring how the walk would have
    accumulated the union of their runs."""
    from . import community_stats as cs

    out = cs._new_acc_one()
    for acc in cells:
        out["total_runs"] += acc["total_runs"]
        out["total_wins"] += acc["total_wins"]
        out["total_abandoned"] += acc.get("total_abandoned") or 0
        out["reward_screens"] += acc.get("reward_screens") or 0
        out["reward_skips"] += acc.get("reward_skips") or 0
        for field in (
            "by_ascension",
            "by_character",
            "rest",
            "ancient",
            "map_danger",
            "floors",
        ):
            for k, v in (acc.get(field) or {}).items():
                rec = out[field].setdefault(k, [0] * len(v))
                if len(rec) < len(v):
                    rec.extend([0] * (len(v) - len(rec)))
                for i, x in enumerate(v):
                    rec[i] += x
        for field in (
            "deaths_encounter",
            "deaths_event",
            "removed",
            "stolen",
            "char_removes",
        ):
            for k, n in (acc.get(field) or {}).items():
                out[field][k] = out[field].get(k, 0) + n
        for eid, opts in (acc.get("events") or {}).items():
            slot = out["events"].setdefault(eid, {})
            for oid, n in opts.items():
                slot[oid] = slot.get(oid, 0) + n
        for c, per in (acc.get("char_asc") or {}).items():
            slot = out["char_asc"].setdefault(c, {})
            for a, v in per.items():
                rec = slot.setdefault(a, [0, 0])
                rec[0] += v[0]
                rec[1] += v[1]
        for c, per in (acc.get("char_rest") or {}).items():
            slot = out["char_rest"].setdefault(c, {})
            for ch, n in per.items():
                slot[ch] = slot.get(ch, 0) + n
        for key, better in (
            ("fastest_win", min),
            ("longest_run", max),
            ("biggest_deck", max),
        ):
            rec = acc.get(key)
            if rec:
                cur = out[key]
                if cur is None or better(cur[0], rec[0]) == rec[0]:
                    out[key] = tuple(rec)
    return out


_DIED_SQL = (
    "NOT coalesce(e.win, false) AND NOT coalesce(e.was_abandoned, false)"
    " AND (coalesce(e.killed_by_encounter, 'NONE') NOT IN ('', 'NONE')"
    " OR coalesce(e.killed_by_event, 'NONE') NOT IN ('', 'NONE'))"
)


def _build_community_cube() -> dict[str, dict]:
    """One pass over the lake producing a community accumulator per bracket
    cell (mode x players x A10 x winrate band)."""
    from . import community_stats as cs

    lake = str(LAKE_DIR)
    con = _connect(build=True)
    accs: dict[str, dict] = {}

    def acc_for(cell: str, char: str | None) -> dict:
        key = f"{cell}|{(char or '').lower()}"
        a = accs.get(key)
        if a is None:
            a = accs[key] = cs._new_acc_one()
        return a

    try:
        _prepare_sources(con, lake)

        for cell, char, asc, runs, wins, abandoned in _headline_cell_rows(lake):
            acc = acc_for(cell, char)
            acc["total_runs"] += runs
            acc["total_wins"] += wins
            acc["total_abandoned"] += abandoned
            for rec in (
                acc["by_ascension"].setdefault(asc, [0, 0, 0]),
                acc["by_character"].setdefault(char, [0, 0, 0]),
            ):
                rec[0] += runs
                rec[1] += wins
                rec[2] += abandoned
            ca = acc["char_asc"].setdefault(char, {}).setdefault(asc, [0, 0])
            ca[0] += runs
            ca[1] += wins

        for col, key in (("encounter", "deaths_encounter"), ("event", "deaths_event")):
            for cell, char, eid, n in con.execute(
                f"SELECT cell, lower(character), killed_by_{col}, count(*) FROM cells"
                f" WHERE NOT win AND killed_by_{col} IS NOT NULL"
                f" AND killed_by_{col} NOT LIKE 'NONE%' GROUP BY 1, 2, 3"
            ).fetchall():
                acc_for(cell, char)[key][eid] = n

        for cell, char, floors, runs, wins in con.execute(
            "WITH per_run AS (SELECT f.run_hash, count(*) AS n"
            f" FROM read_parquet('{lake}/floors.parquet') f"
            " JOIN cells e ON f.run_hash = e.run_hash GROUP BY 1)"
            " SELECT e.cell, lower(e.character), p.n, count(*),"
            " count(*) FILTER (e.win) FROM per_run p"
            " JOIN cells e ON p.run_hash = e.run_hash GROUP BY 1, 2, 3"
        ).fetchall():
            acc_for(cell, char)["floors"][int(floors)] = [runs, wins]

        for cell, char, act, ptype, visits, dmg, deaths in con.execute(
            "WITH typed AS (SELECT f.run_hash, f.act, f.floor_idx, f.map_point_type,"
            " [struct_pack(damage_taken := x.damage_taken, max_hp := x.max_hp)"
            " FOR x IN f.players] AS players,"
            " e.cell AS cell, lower(e.character) AS ch,"
            f" {_DIED_SQL} AS died"
            f" FROM read_parquet('{lake}/floors.parquet') f"
            " JOIN cells e ON f.run_hash = e.run_hash"
            " WHERE f.map_point_type IS NOT NULL AND f.map_point_type <> '')"
            ", visits AS (SELECT cell, ch, act, map_point_type, count(*) AS v,"
            " sum(least(100.0, greatest(0, coalesce(ps.u.damage_taken, 0)) * 100.0"
            " / ps.u.max_hp)) AS dmg FROM typed,"
            " LATERAL (SELECT unnest(players) AS u) ps"
            " WHERE coalesce(ps.u.max_hp, 0) > 0 GROUP BY 1, 2, 3, 4)"
            ", lastf AS (SELECT cell, ch, run_hash, arg_max(act, act * 10000 + floor_idx)"
            " AS act, arg_max(map_point_type, act * 10000 + floor_idx) AS mpt"
            " FROM typed WHERE died GROUP BY 1, 2, 3)"
            ", deaths AS (SELECT cell, ch, act, mpt, count(*) AS d FROM lastf"
            " GROUP BY 1, 2, 3, 4)"
            " SELECT v.cell, v.ch, v.act, v.map_point_type, v.v, v.dmg, coalesce(d.d, 0)"
            " FROM visits v LEFT JOIN deaths d"
            " ON v.cell = d.cell AND v.ch = d.ch AND v.act = d.act"
            " AND v.map_point_type = d.mpt"
        ).fetchall():
            acc_for(cell, char)["map_danger"][(int(act), ptype)] = [
                visits,
                float(dmg or 0.0),
                deaths,
            ]

        for cell, char, eid, oid, n in con.execute(
            "SELECT e.cell, lower(e.character), v.event, v.option, count(*)"
            f" FROM {_event_choices_src(lake)} v"
            " JOIN cells e ON v.run_hash = e.run_hash GROUP BY 1, 2, 3, 4"
        ).fetchall():
            if eid and oid:
                acc_for(cell, char)["events"].setdefault(eid, {})[oid] = n

        for cell, char, choice, ps_char, n, wins, low in con.execute(
            "SELECT e.cell, lower(e.character), r.choice,"
            " coalesce(pc.character, lower(e.character)), count(*),"
            " count(*) FILTER (e.win), count(*) FILTER (r.ref_mx > 0"
            " AND r.ref_hp IS NOT NULL AND r.ref_hp * 2 < r.ref_mx)"
            f" FROM read_parquet('{lake}/rest_choices.parquet') r"
            " JOIN cells e ON r.run_hash = e.run_hash"
            " LEFT JOIN pid_char pc ON r.run_hash = pc.run_hash"
            " AND r.player_id = pc.player_id GROUP BY 1, 2, 3, 4"
        ).fetchall():
            acc = acc_for(cell, char)
            rec = acc["rest"].setdefault(choice, [0, 0, 0])
            rec[0] += n
            rec[1] += wins
            rec[2] += low
            crest = acc["char_rest"].setdefault(ps_char, {})
            crest[choice] = crest.get(choice, 0) + n

        for cell, char, rid, chosen, offered in con.execute(
            "WITH offers AS (SELECT cell, run_char, coalesce((ac.u).TextKey,"
            " CASE WHEN (ac.u).title.\"key\" LIKE '%.%' THEN"
            ' substr((ac.u).title."key", strpos((ac.u).title."key", \'.\') + 1)'
            ' ELSE (ac.u).title."key" END) AS rid, (ac.u).was_chosen AS wc'
            " FROM pfloors, LATERAL (SELECT unnest((p).ancient_choice) AS u) ac)"
            " SELECT cell, run_char, rid, count(*) FILTER (coalesce(wc, false)), count(*)"
            " FROM offers WHERE rid IS NOT NULL AND rid <> ''"
            " AND upper(rid) NOT LIKE 'NONE%' GROUP BY 1, 2, 3"
        ).fetchall():
            acc_for(cell, char)["ancient"][rid] = [chosen, offered]

        for cell, char, cid, hopper, ps_char, n in con.execute(
            "WITH rem AS (SELECT cell, run_char, hopper_floor,"
            " coalesce(pc.character, f.run_char) AS ps_char,"
            " coalesce(json_extract_string(cr.u, '$.card.id'),"
            " json_extract_string(cr.u, '$.id'),"
            " CASE WHEN json_type(cr.u) = 'VARCHAR' THEN cr.u::VARCHAR END) AS raw"
            " FROM pfloors f LEFT JOIN pid_char pc ON f.run_hash = pc.run_hash"
            " AND (f.p).player_id = pc.player_id,"
            " LATERAL (SELECT unnest((f.p).cards_removed) AS u) cr)"
            " SELECT cell, run_char, CASE WHEN upper(split_part(raw, '.', -1)) LIKE 'STRIKE_%'"
            " THEN 'STRIKE' WHEN upper(split_part(raw, '.', -1)) LIKE 'DEFEND_%'"
            " THEN 'DEFEND' ELSE upper(split_part(raw, '.', -1)) END,"
            " hopper_floor, ps_char, count(*) FROM rem"
            " WHERE raw IS NOT NULL AND raw <> ''"
            " AND upper(split_part(raw, '.', -1)) NOT LIKE 'NONE%' GROUP BY 1, 2, 3, 4, 5"
        ).fetchall():
            acc = acc_for(cell, char)
            if hopper:
                acc["stolen"][cid] = acc["stolen"].get(cid, 0) + n
            else:
                acc["removed"][cid] = acc["removed"].get(cid, 0) + n
                acc["char_removes"][ps_char] = acc["char_removes"].get(ps_char, 0) + n

        for cell, char, screens, skips in con.execute(
            "SELECT cell, run_char, count(*),"
            " count(*) FILTER (NOT list_bool_or(picks_list))"
            " FROM pfloors WHERE len(picks_list) > 0 GROUP BY 1, 2"
        ).fetchall():
            acc = acc_for(cell, char)
            acc["reward_screens"] = screens
            acc["reward_skips"] = skips

        for cell, char, fw, fwh, lr, lrh, bd, bdh in con.execute(
            _records_sql(lake)
        ).fetchall():
            acc = acc_for(cell, char)
            if fw is not None:
                acc["fastest_win"] = (int(fw), fwh)
            if lr is not None:
                acc["longest_run"] = (int(lr), lrh)
            if bd:
                acc["biggest_deck"] = (int(bd), bdh)

        return accs
    finally:
        con.close()


# ── Codex Elo from the lake ──────────────────────────────────────────────────
# Both Elos are Bradley-Terry fits over aggregated pair counts, so they are
# order-independent: extract the same pairs the walk extracts and feed the
# same solver, and the ratings match by construction.


def _ids_temp_table(con, name: str, ids) -> None:
    con.execute(f"CREATE OR REPLACE TEMP TABLE {name} (cid VARCHAR)")
    rows = [(i,) for i in ids]
    if rows:
        con.executemany(f"INSERT INTO {name} VALUES (?)", rows)


# The reserved competitor id for "took nothing" on a card-reward screen. Not
# a real card id (verified against the catalog), so it can never collide.
SKIP_ID = "SKIP"

# One row per (screen, offered card): who was on the screen and whether they
# were taken. Requires the `eligible` view and the `excluded_cards` temp table.
_CHOICES_CTE = """
            choices AS (
              SELECT c.run_hash, c.act, c.floor_idx, c.player_idx AS pidx,
                c.card AS cid, c.picked, coalesce(upper(c.character), '') AS ch
              FROM read_parquet('{lake}/card_choices.parquet') c
              JOIN eligible e ON c.run_hash = e.run_hash
              WHERE c.is_card
                AND c.card NOT IN (SELECT cid FROM excluded_cards)
            )"""


def _ensure_choice_rows(con) -> None:
    """Materialize the card-choice rows once. The pair query references the
    extraction five times and the skip counts once more; each reference
    rereads card_choices.parquet unless the rows are a real table.

    A REAL table in the scratch db, not TEMP: temp tables sit inside
    DuckDB's memory budget, and the ~50M-row materialization plus the pair
    self-join on top OOM'd the 4.5GB cap mid-cycle (2026-08-28). On-disk it
    pages through the buffer pool like pfloors, and the next cycle's
    scratch reset cleans it up."""
    from . import run_entity_stats as res

    con.execute(_eligible_sql(LAKE_DIR))
    _ids_temp_table(con, "excluded_cards", res._non_reward_card_ids())
    con.execute(
        "CREATE TABLE IF NOT EXISTS choice_rows AS WITH "
        + _CHOICES_CTE.format(lake=LAKE_DIR)
        + " SELECT * FROM choices"
    )


# A free relic choice: not a shop shelf, two or more options, fewer taken
# than offered (a list where everything was taken is relics gained on that
# floor, not a decision), and never a starter relic.
_FREE_RELIC_SCREEN = (
    "NOT {a}.is_shop AND {a}.n_options >= 2 AND {a}.n_picked < {a}.n_options"
)

_RELIC_CHOICES_SQL = """
CREATE TABLE IF NOT EXISTS relic_choice_rows AS
SELECT c.run_hash, c.act, c.floor_idx, c.player_idx AS pidx,
  c.relic AS cid, c.picked, {ch} AS ch
FROM read_parquet('{lake}/relic_choices.parquet') c
JOIN eligible e ON c.run_hash = e.run_hash
{seat_join}
WHERE {free} AND {allowed}
"""


def _seat_character_sql(run: str, idx: str) -> tuple[str, str]:
    """(join clause, character expression) naming the seat's character
    from players.parquet, or an empty character for a lake without it."""
    if not (LAKE_DIR / "players.parquet").exists():
        return "", "''"
    return (
        f"LEFT JOIN read_parquet('{LAKE_DIR}/players.parquet') pl"
        f" ON pl.run_hash = {run} AND pl.player_idx = {idx}",
        "coalesce(upper(pl.character), '')",
    )


def _relic_option_guard(con, alias: str) -> str:
    """Predicate keeping only relics that can be a real choice: never a
    starter, and only official catalog ids when the catalog is readable
    (a modded relic on a screen must not pair against official ones)."""
    from . import run_entity_stats as res

    _ids_temp_table(con, "starter_relics", res._starter_relic_ids())
    official = res._official_relic_ids()
    _ids_temp_table(con, "official_relics", official)
    guard = f"{alias}.relic NOT IN (SELECT cid FROM starter_relics)"
    if official:
        guard += f" AND {alias}.relic IN (SELECT cid FROM official_relics)"
    return guard


def relic_choices_available() -> bool:
    return (LAKE_DIR / "relic_choices.parquet").exists()


def _ensure_relic_choice_rows(con) -> None:
    """The relic analogue of choice_rows: one row per option on a free
    relic screen (ancient offers, boss relics, two-option events). Shop
    shelves are left out -- a price is not a preference."""
    con.execute(_eligible_sql(LAKE_DIR))
    seat_join, ch = _seat_character_sql("c.run_hash", "c.player_idx")
    con.execute(
        _RELIC_CHOICES_SQL.format(
            lake=LAKE_DIR,
            free=_FREE_RELIC_SCREEN.format(a="c"),
            allowed=_relic_option_guard(con, "c"),
            seat_join=seat_join,
            ch=ch,
        )
    )


def _ensure_run_tiers(con) -> None:
    """Skill-ladder tier (A10 flag + winrate band) per eligible run, from
    the same user-winrate cells the community cube uses — so per-bracket
    Elo agrees with the cube's pick/win slices on who belongs to a
    bracket. Real table in the scratch db, like choice_rows."""
    _ensure_cells(con, str(LAKE_DIR))
    con.execute(
        "CREATE TABLE IF NOT EXISTS run_tiers AS "
        "SELECT run_hash, split_part(cell, '|', 2)::INT AS pc, "
        "split_part(cell, '|', 3)::INT AS a10, "
        "split_part(cell, '|', 4)::INT AS band, "
        "split_part(cell, '|', 5) AS ver FROM cells"
    )


_PAIR_BUCKETS = 8
_ELO_PLAYER_COUNTS = (1, 2, 3, 4)
_ELO_SKILL_FITS = (("a10", 0), ("wr30", 1), ("wr50", 2), ("wr75", 3))


def reward_pair_counts_by_tier(
    con=None, table: str = "choice_rows"
) -> dict[tuple[int, int, str, str, int], dict[tuple[str, str], int]]:
    """(a10, band, version, character, players) -> {(picked, skipped) -> count} over
    screens, mirroring the walk: eligible runs only, CARD-namespaced ids,
    curses/status excluded. Ladder brackets fold cumulatively from the
    cells (a10 = every a10 cell, wr50 = a10 cells with band >= 2), and the
    all-runs pairs are the sum over everything — one grouped extraction
    serves every fit.

    SKIP is a rated competitor: every screen implicitly offers "take
    nothing". A picked card beats SKIP; on a screen where nothing was
    taken, SKIP beats each offered card. A skipped card vs SKIP on a taken
    screen is unobserved — the player rejected it in favor of the pick,
    not in favor of skipping."""
    own = con is None
    if own:
        con = _connect(build=True)
    try:
        if table == "relic_choice_rows":
            _ensure_relic_choice_rows(con)
        else:
            _ensure_choice_rows(con)
        _ensure_run_tiers(con)
        # Relational form: a pick beats each pass on its own screen, so a
        # 1-to-K join on the screen key streams straight into a compact
        # count() hash. The previous per-screen list build (pair_screens)
        # pinned list-aggregate state for every screen at once and OOM'd
        # the 4.5GB cap on the first full-corpus run (2026-09-01); plain
        # count aggregates and hash joins spill, lists don't.
        tiers: dict[tuple[int, int, str, str, int], dict[tuple[str, str], int]] = {}

        def cell(a10, band, ver, ch, pc):
            return tiers.setdefault(
                (int(a10), int(band), ver or "", ch or "", int(pc)), {}
            )

        # The pick x pass join is run in hash-bucketed passes on two
        # threads: its grouped result (pairs x tier cells) is tens of
        # millions of groups, and the per-thread aggregate state for the
        # whole corpus at once needed ~4GB (OOM'd the 3500MB cap,
        # 2026-09-02). Buckets partition by screen, so each pass's counts
        # are disjoint and simply add up.
        con.execute("SET threads=2")
        try:
            for b in range(_PAIR_BUCKETS):
                for a10, band, ver, ch, pc, w, lo, n in con.execute(
                    f"""
                    SELECT t.a10, t.band, t.ver, p.ch, t.pc, p.cid, q.cid, count(*)
                    FROM {table} p
                    JOIN {table} q
                      ON q.run_hash = p.run_hash AND q.act = p.act
                     AND q.floor_idx = p.floor_idx AND q.pidx = p.pidx
                    JOIN run_tiers t ON t.run_hash = p.run_hash
                    WHERE p.picked AND NOT q.picked AND p.cid <> q.cid
                      AND hash(p.run_hash) % {_PAIR_BUCKETS} = {b}
                    GROUP BY 1, 2, 3, 4, 5, 6, 7
                    """
                ).fetchall():
                    d = cell(a10, band, ver, ch, pc)
                    d[(w, lo)] = d.get((w, lo), 0) + n
        finally:
            con.execute("SET threads=5")
        for a10, band, ver, ch, pc, cid, n in con.execute(
            f"""
            SELECT t.a10, t.band, t.ver, c.ch, t.pc, c.cid, count(*)
            FROM {table} c JOIN run_tiers t ON t.run_hash = c.run_hash
            WHERE c.picked
            GROUP BY 1, 2, 3, 4, 5, 6
            """
        ).fetchall():
            cell(a10, band, ver, ch, pc)[(cid, SKIP_ID)] = n
        for a10, band, ver, ch, pc, cid, n in con.execute(
            f"""
            SELECT t.a10, t.band, t.ver, c.ch, t.pc, c.cid, count(*)
            FROM {table} c
            JOIN run_tiers t ON t.run_hash = c.run_hash
            ANTI JOIN (
              SELECT DISTINCT run_hash, act, floor_idx, pidx
              FROM {table} WHERE picked
            ) ps ON c.run_hash = ps.run_hash AND c.act = ps.act
                AND c.floor_idx = ps.floor_idx AND c.pidx = ps.pidx
            WHERE NOT c.picked
            GROUP BY 1, 2, 3, 4, 5, 6
            """
        ).fetchall():
            cell(a10, band, ver, ch, pc)[(SKIP_ID, cid)] = n
        return tiers
    finally:
        if own:
            con.close()


def fold_tier_pairs(
    tiers: dict[tuple, dict[tuple[str, str], int]],
    a10_only: bool = False,
    min_band: int = 0,
    version: str | None = None,
    character: str | None = None,
    players: int | None = None,
) -> dict[tuple[str, str], int]:
    """Cumulative fold of tiered pair counts: the all-runs pairs with the
    defaults, a skill-ladder bracket's subset, one game version's, one
    character's seats, or one party size's runs (4 means four or more)."""
    out: dict[tuple[str, str], int] = {}
    for key, d in tiers.items():
        a10, band, ver = key[0], key[1], key[2]
        ch = key[3] if len(key) > 3 else ""
        if a10_only and a10 != 1:
            continue
        if band < min_band:
            continue
        if version is not None and ver != version:
            continue
        if character is not None and ch != character:
            continue
        if players is not None and (key[4] if len(key) > 4 else 1) != players:
            continue
        for k, n in d.items():
            out[k] = out.get(k, 0) + n
    return out


def reward_pair_counts(con=None) -> dict[tuple[str, str], int]:
    """All-runs (picked, skipped) pair counts — the tiered extraction
    summed over every cell."""
    return fold_tier_pairs(reward_pair_counts_by_tier(con))


def skip_screen_counts(con=None, table: str = "choice_rows") -> dict:
    """Card-reward screen totals for the SKIP pseudo-entry: offered = every
    screen shown, picked = screens where nothing was taken, with the same
    3-bucket act split the card pick entries use."""
    own = con is None
    if own:
        con = _connect(build=True)
    try:
        if table == "relic_choice_rows":
            _ensure_relic_choice_rows(con)
        else:
            _ensure_choice_rows(con)
        rows = con.execute(
            f"""
            WITH screens AS (
              SELECT run_hash, act, floor_idx, pidx,
                bool_or(picked) AS any_pick
              FROM {table} GROUP BY 1, 2, 3, 4
            )
            SELECT least(act, 2), count(*), count(*) FILTER (NOT any_pick)
            FROM screens GROUP BY 1
            """
        ).fetchall()
        off_act = [0, 0, 0]
        pick_act = [0, 0, 0]
        for bucket, total, skipped in rows:
            b = min(max(int(bucket or 0), 0), 2)
            off_act[b] += int(total)
            pick_act[b] += int(skipped)
        return {
            "offered": sum(off_act),
            "picked": sum(pick_act),
            "off_act": off_act,
            "pick_act": pick_act,
        }
    finally:
        if own:
            con.close()


def upgrade_pair_counts(con=None) -> dict[tuple[str, str], int]:
    """All-runs (upgraded, eligible-but-skipped) pair counts — the tiered
    extraction summed over every cell."""
    return fold_upgrade_pairs(upgrade_pair_counts_by_tier(con))


def fold_upgrade_pairs(
    tiers: dict[tuple[int, int, int, str], dict[tuple[str, str], int]],
    a10_only: bool = False,
    min_band: int = 0,
    players: int | None = None,
    character: str | None = None,
) -> dict[tuple[str, str], int]:
    """Fold of tiered upgrade pair counts: every cell with the defaults, a
    skill-ladder bracket's subset, one party size's runs, or one seat
    character's Smith choices."""
    out: dict[tuple[str, str], int] = {}
    for (a10, band, pc, ch), d in tiers.items():
        if a10_only and a10 != 1:
            continue
        if band < min_band:
            continue
        if players is not None and pc != players:
            continue
        if character is not None and ch != character:
            continue
        for k, n in d.items():
            out[k] = out.get(k, 0) + n
    return out


def upgrade_pair_counts_by_tier(
    con=None,
) -> dict[tuple[int, int, int, str], dict[tuple[str, str], int]]:
    """(a10, band, players, seat character) -> {(upgraded, eligible-but-skipped)
    -> count}; see smith_extract."""
    return smith_extract(con)[0]


def _smith_winners_table(con, upg_filter: str) -> None:
    con.execute(
        f"""
        CREATE OR REPLACE TABLE upg_winners AS
        WITH pmap AS (
          SELECT run_hash, player_id, player_idx
          FROM read_parquet('{LAKE_DIR}/players.parquet')
          WHERE player_id IS NOT NULL
        ),
        nplayers AS (
          -- players.parquet holds the document's own seat, and upgrades
          -- only that seat's smiths, so a lone row is the seat whatever
          -- player id the floor stats carry.
          SELECT run_hash, count(*) AS np, min(player_idx) AS only_idx
          FROM read_parquet('{LAKE_DIR}/players.parquet') GROUP BY 1
        ),
        smith AS (
          SELECT u.run_hash,
            CASE WHEN n.np = 1 THEN n.only_idx ELSE pm.player_idx END AS pidx,
            u.floor AS gfloor, u.card, e.win, upper(e.character) AS host
          FROM read_parquet('{LAKE_DIR}/upgrades.parquet') u
          JOIN eligible e ON u.run_hash = e.run_hash
          JOIN nplayers n ON u.run_hash = n.run_hash
          LEFT JOIN pmap pm ON u.run_hash = pm.run_hash
            AND u.player_id = pm.player_id
          WHERE n.np = 1 OR pm.player_idx IS NOT NULL
        )
        SELECT s.run_hash, s.pidx, s.gfloor, s.card, s.win,
          coalesce(nullif(upper(p.character), ''), s.host, '') AS ch
        FROM smith s
        LEFT JOIN read_parquet('{LAKE_DIR}/players.parquet') p
          ON p.run_hash = s.run_hash AND p.player_idx = s.pidx
        WHERE s.pidx IS NOT NULL AND s.card {upg_filter}
        """
    )


def smith_extract(
    con=None,
) -> tuple[
    dict[tuple[int, int, int, str], dict[tuple[str, str], int]],
    dict[str, dict[str, list[int]]],
]:
    """Rest-site Smith decisions, in two shapes.

    Pairs: (a10, band, players, seat character) -> {(upgraded,
    eligible-but-skipped) -> count}, replaying _walk_rest_upgrade_choices
    set-by-set: the eligible pool is the player's upgradeable final-deck
    cards present by that floor, minus cards already smithed at an earlier
    decision this run.

    Counts: "mode|players|a10|band|CHARACTER" -> {card: [smiths, wins]},
    one per card upgraded at a Smith, the seat's own character."""
    from . import run_entity_stats as res

    upgradeable = res._upgradeable_card_ids()
    own = con is None
    if own:
        con = _connect(build=True)
    try:
        con.execute(_eligible_sql(LAKE_DIR))
        _ensure_run_tiers(con)
        _ids_temp_table(con, "upg_ids", upgradeable)
        upg_filter = "IN (SELECT cid FROM upg_ids)" if upgradeable else "IS NOT NULL"
        _smith_winners_table(con, upg_filter)
        rows = con.execute(
            f"""
            WITH winners AS (SELECT * FROM upg_winners),
            events AS (
              SELECT DISTINCT run_hash, pidx, gfloor FROM winners
            ),
            first_up AS (
              SELECT run_hash, pidx, card, min(gfloor) AS fu
              FROM winners GROUP BY 1, 2, 3
            ),
            deck_min AS (
              SELECT d.run_hash, d.player_idx AS pidx, d.card,
                min(coalesce(d.floor_added, 0)) AS fa
              FROM read_parquet('{LAKE_DIR}/deck.parquet') d
              JOIN eligible e ON d.run_hash = e.run_hash
              WHERE d.card {upg_filter}
                AND d.run_hash IN (SELECT run_hash FROM events)
              GROUP BY 1, 2, 3
            ),
            deck_fu AS (
              SELECT dm.run_hash, dm.pidx, dm.card, dm.fa, f2.fu
              FROM deck_min dm
              LEFT JOIN first_up f2 ON f2.run_hash = dm.run_hash
                AND f2.pidx = dm.pidx AND f2.card = dm.card
            ),
            losers AS (
              SELECT ev.run_hash, ev.pidx, ev.gfloor, dm.card
              FROM events ev
              JOIN deck_fu dm ON ev.run_hash = dm.run_hash AND ev.pidx = dm.pidx
              WHERE dm.fa <= ev.gfloor
                AND (dm.fu IS NULL OR dm.fu > ev.gfloor)
            )
            SELECT t.a10, t.band, t.pc, w.ch, w.card, l.card, count(*)
            FROM winners w
            JOIN losers l ON w.run_hash = l.run_hash AND w.pidx = l.pidx
              AND w.gfloor = l.gfloor
            JOIN run_tiers t ON t.run_hash = w.run_hash
            WHERE w.card <> l.card
            GROUP BY 1, 2, 3, 4, 5, 6
            """
        ).fetchall()
        tiers: dict[tuple[int, int, int, str], dict[tuple[str, str], int]] = {}
        for a10, band, pc, ch, w, lo, n in rows:
            key = (int(a10), int(band), int(pc), ch or "")
            tiers.setdefault(key, {})[(w, lo)] = n
        count_rows = con.execute(
            """
            SELECT split_part(c.cell, '|', 1), t.pc, t.a10, t.band, w.ch, w.card,
              count(*), count(*) FILTER (w.win)
            FROM (
              SELECT DISTINCT run_hash, pidx, gfloor, card, win, ch FROM upg_winners
            ) w
            JOIN run_tiers t ON t.run_hash = w.run_hash
            JOIN cells c ON c.run_hash = w.run_hash
            GROUP BY 1, 2, 3, 4, 5, 6
            """
        ).fetchall()
        counts: dict[str, dict[str, list[int]]] = {}
        for mode, pc, a10, band, ch, card, n, wins in count_rows:
            cell = f"{mode}|{int(pc)}|{int(a10)}|{int(band)}|{ch or ''}"
            counts.setdefault(cell, {})[card] = [int(n), int(wins)]
        return tiers, counts
    finally:
        try:
            con.execute("DROP TABLE IF EXISTS upg_winners")
        except Exception:
            pass
        if own:
            con.close()


def compute_lake_elo() -> dict:
    """Card-reward Elo and upgrade Elo fitted from the lake with the same
    Bradley-Terry solver the walk uses."""
    from . import run_entity_stats as res

    reward = reward_pair_counts()
    upgrade = upgrade_pair_counts()
    card_elo, _ = res._compute_codex_elo(reward)
    upgrade_elo, _ = res._compute_codex_elo(upgrade)
    return {
        "card_elo": card_elo,
        "upgrade_elo": upgrade_elo,
        "reward_pairs": len(reward),
        "upgrade_pairs": len(upgrade),
    }


# ── Entity store: the snapshot cache's per-entity aggregates, from the lake ──

_ENTITY_STORE_NAME = "entity_store.json"


def build_entity_store() -> dict | None:
    """Compute the all-bracket per-entity aggregates (picks, wins,
    by-character, reward metrics, Elos, base/upgraded, relic act buckets,
    relic removals) and store them beside the parquet. Ingest-time only;
    the serving swap reads this instead of the walked snapshot."""
    if not available(*_SERVE_FILES[1:]):
        logger.info("entity store skipped: lake incomplete")
        return None

    from . import run_entity_stats as res

    con = _connect(build=True)
    try:
        con.execute(_eligible_sql(LAKE_DIR))
        entities: dict[str, dict[str, dict]] = {
            "cards": {},
            "relics": {},
            "potions": {},
        }

        def entry(etype: str, eid: str) -> dict:
            return entities[etype].setdefault(
                eid,
                {
                    "picks": 0,
                    "wins": 0,
                    "by_character": {},
                    "last_submitted_at": None,
                    "last_run_hash": None,
                },
            )

        # Seat-set membership + per-character splits + last-seen, one query
        # per membership table; wax relic copies land in their own block.
        _ensure_potion_seats(con)
        for etype, table, col, _floor in _CUBE_TABLES:
            for eid, char, picks, wins, last_ts, last_hash in con.execute(
                _MEMBERSHIP_SQL.format(
                    col=col,
                    source=_source(table),
                    where=_membership_where(table, con),
                )
            ).fetchall():
                a = entry(etype, eid)
                a["picks"] += picks
                a["wins"] += wins
                ch = char or ""
                sub = a["by_character"].setdefault(ch, {"picks": 0, "wins": 0})
                sub["picks"] += picks
                sub["wins"] += wins
                ts = str(last_ts) if last_ts is not None else None
                if ts and (a["last_submitted_at"] or "") < ts:
                    a["last_submitted_at"] = ts
                    a["last_run_hash"] = last_hash
        if _relics_have_wax(con):
            for eid, _char, picks, wins, _ts, _hash in con.execute(
                _MEMBERSHIP_SQL.format(
                    col="relic",
                    source=_source("relics"),
                    where=_membership_where("relics", con, wax=True),
                )
            ).fetchall():
                wax = entry("relics", eid).setdefault("wax", {"picks": 0, "wins": 0})
                wax["picks"] += picks
                wax["wins"] += wins
        if _relics_have_removed(con):
            for eid in entities["relics"]:
                entities["relics"][eid].setdefault("removed", 0)
            for eid, removed in con.execute(
                f"""
                SELECT m.relic, count(*)
                FROM (
                  SELECT DISTINCT run_hash, player_idx, relic
                  FROM read_parquet('{LAKE_DIR}/relics.parquet')
                  WHERE coalesce(removed, false)
                ) m
                JOIN eligible e ON m.run_hash = e.run_hash
                GROUP BY 1
                """
            ).fetchall():
                entry("relics", eid)["removed"] = int(removed)
        for eid, used in con.execute(
            _POTION_USED_SQL.format(used=_potion_used_rows())
        ).fetchall():
            entry("potions", eid)["used"] = used

        # Card-reward offer/pick counts with 3 act buckets (A1/A2/A3+),
        # read off the shared choice_rows materialization -- the pair fits
        # reuse the same scratch table later on their own connection, so
        # the floors unnest happens once per cycle instead of twice.
        _ensure_choice_rows(con)
        offer_tables = [("cards", "choice_rows")]
        if relic_choices_available():
            _ensure_relic_choice_rows(con)
            offer_tables.append(("relics", "relic_choice_rows"))
        for etype, table in offer_tables:
            for eid, bucket, offered, picked in con.execute(
                f"""
                SELECT cid, least(act, 2), count(*), count(*) FILTER (picked)
                FROM {table} GROUP BY 1, 2
                """
            ).fetchall():
                a = entry(etype, eid)
                if "offered" not in a:
                    a.update(
                        {
                            "offered": 0,
                            "picked": 0,
                            "off_act": [0, 0, 0],
                            "pick_act": [0, 0, 0],
                        }
                    )
                a["offered"] += offered
                a["picked"] += picked
                a["off_act"][bucket] += offered
                a["pick_act"][bucket] += picked

        # Base vs upgraded deck membership: run-set semantics.
        for eid, upgraded, picks, wins in con.execute(
            f"""
            WITH sets AS (
              SELECT DISTINCT d.run_hash, d.card,
                coalesce(d.upgrade_level, 0) > 0 AS upgraded
              FROM read_parquet('{LAKE_DIR}/deck.parquet') d
              JOIN eligible e ON d.run_hash = e.run_hash
            )
            SELECT s.card, s.upgraded, count(*), count(*) FILTER (e.win)
            FROM sets s JOIN eligible e ON s.run_hash = e.run_hash
            GROUP BY 1, 2
            """
        ).fetchall():
            a = entry("cards", eid)
            a["upg" if upgraded else "base"] = {"picks": picks, "wins": wins}

        # Relic acquisition acts: per-run dedupe, act bounds from the floors
        # table, modded-relic runs skipped entirely (their pickup floors lie).
        official_relics = res._official_relic_ids()
        _ids_temp_table(con, "official_relics", official_relics)
        modded_guard = (
            "AND r.run_hash NOT IN (SELECT DISTINCT run_hash"
            f" FROM read_parquet('{LAKE_DIR}/relics.parquet')"
            " WHERE relic NOT IN (SELECT cid FROM official_relics))"
            if official_relics
            else ""
        )
        for eid, bucket, picks, wins in con.execute(
            f"""
            WITH bounds AS (
              -- The proven form: a row-level window over floors.parquet that
              -- spills under the cap. A cheaper GROUP BY variant OOM'd this
              -- stage twice on 2026-08-28 (passes in isolation, dies on the
              -- build connection's real buffer-pool state) — don't retry it
              -- without reproducing that state.
              SELECT f.run_hash, f.act, max(cum) AS bound FROM (
                SELECT run_hash, act,
                  count(*) OVER (PARTITION BY run_hash
                    ORDER BY act, floor_idx) AS cum
                FROM read_parquet('{LAKE_DIR}/floors.parquet')
              ) f GROUP BY 1, 2
            ),
            picks AS (
              SELECT DISTINCT r.run_hash, r.relic,
                coalesce(least((SELECT min(b.act) FROM bounds b
                  WHERE b.run_hash = r.run_hash AND r.floor_added <= b.bound),
                  2), 2) AS bucket
              FROM read_parquet('{LAKE_DIR}/relics.parquet') r
              JOIN eligible e ON r.run_hash = e.run_hash
              WHERE r.floor_added IS NOT NULL AND r.floor_added >= 1
                {modded_guard}
            )
            SELECT p.relic, p.bucket, count(*), count(*) FILTER (e.win)
            FROM picks p JOIN eligible e ON p.run_hash = e.run_hash
            GROUP BY 1, 2
            """
        ).fetchall():
            a = entry("relics", eid)
            if "act_picks" not in a:
                a["act_picks"] = [0, 0, 0]
                a["act_wins"] = [0, 0, 0]
            a["act_picks"][int(bucket)] += picks
            a["act_wins"][int(bucket)] += wins

        totals = dict(
            zip(
                ("total_runs", "total_wins", "total_seats"),
                con.execute(
                    f"""
                    SELECT count(*), count(*) FILTER (e.win),
                      sum(coalesce(n.np, e.player_count, 1))::BIGINT
                    FROM eligible e
                    LEFT JOIN (
                      SELECT run_hash, count(*) AS np
                      FROM read_parquet('{LAKE_DIR}/players.parquet') GROUP BY 1
                    ) n ON e.run_hash = n.run_hash
                    """
                ).fetchone(),
            )
        )
        data_through = str(
            con.execute(
                f"SELECT max(submitted_at) FROM read_parquet('{LAKE_DIR}/runs.parquet')"
            ).fetchone()[0]
        )
    finally:
        con.close()

    def _prior_store_elo() -> dict:
        """The store currently on disk -- the previous generation's, since
        this build hasn't published yet: base/upgrade/relic Elo maps, the
        skip block, the raw Bradley-Terry strengths (next cycle's warm
        start) and the per-bracket maps."""
        import json as _json

        out = {
            "base": {},
            "upg": {},
            "relic": {},
            "skip": None,
            "strengths": {},
            "bracket": {},
        }
        try:
            prior = _json.loads((LAKE_DIR / _ENTITY_STORE_NAME).read_text())
            cards = prior["entities"]["cards"]
            relics = prior["entities"].get("relics") or {}
        except Exception:
            return out
        out["base"] = {
            k: v["elo"] for k, v in cards.items() if v.get("elo") is not None
        }
        out["upg"] = {
            k: v["upg"]["elo"]
            for k, v in cards.items()
            if v.get("upg") and v["upg"].get("elo") is not None
        }
        out["relic"] = {
            k: v["elo"] for k, v in relics.items() if v.get("elo") is not None
        }
        out["skip"] = prior.get("skip")
        out["strengths"] = prior.get("elo_strengths") or {}
        out["bracket"] = prior.get("bracket_elo") or {}
        return out

    # Each Elo pair extraction gets its own fresh connection: two hours of
    # session state must not sit under the heaviest joins in the build. A
    # failed fit carries the prior store's ratings forward (slightly stale
    # Elo beats a published store with holes) instead of destroying
    # everything computed above.
    # SKIP rides the reward fit: the pair counts already contain it, and the
    # entities loop below ignores it (not a card id), so its rating and the
    # screen totals live in a dedicated store block instead of a ghost row.
    # The skip counts and the pair extraction share one connection so the
    # choice_rows materialization happens once, not per builder; the prior
    # store's strengths warm-start both fits (a near-identical ladder
    # converges in a few MM iterations instead of hundreds).
    prior = _prior_store_elo()
    prior_strengths = prior["strengths"]
    strengths_out: dict[str, dict] = {}
    bracket_elo: dict[str, dict] = {}

    def _fit_family(
        ccon,
        etype: str,
        table: str,
        strength_key: str,
        prefix: str,
        skip_block: dict | None,
    ) -> None:
        tiers = reward_pair_counts_by_tier(ccon, table=table)
        elo, strengths = res._compute_codex_elo(
            fold_tier_pairs(tiers), warm=prior_strengths.get(strength_key)
        )
        strengths_out[strength_key] = {k: round(v, 5) for k, v in strengths.items()}
        for eid, rating in elo.items():
            if eid in entities[etype]:
                entities[etype][eid]["elo"] = rating
        # Skill-ladder refits from the same extraction, warm-started
        # from the fresh all-runs strengths so each converges in a few
        # iterations. Thin entries drop out per bracket (the min-games
        # floor), which serving reads as "no Elo in that slice".
        skip_by_bracket: dict[str, float | None] = {}
        for name, min_band in _ELO_SKILL_FITS:
            be, _p = res._compute_codex_elo(
                fold_tier_pairs(tiers, a10_only=True, min_band=min_band),
                warm=strengths,
            )
            skip_by_bracket[name] = be.pop(SKIP_ID, None)
            bracket_elo[f"{prefix}{name}"] = be
        for ver in cube_versions():
            bev, _pv = res._compute_codex_elo(
                fold_tier_pairs(tiers, version=ver), warm=strengths
            )
            bev.pop(SKIP_ID, None)
            if bev:
                bracket_elo[f"{prefix}ver:{ver}"] = bev
        # One fit per character: who is choosing changes what a card is
        # worth, so a character view must not read the all-cast rating.
        official_chars = res._official_character_ids()
        present = {k[3] for k in tiers if len(k) > 3 and k[3]}
        for ch in sorted(present & official_chars if official_chars else present):
            for suffix, kw in (("", {}), (":a10", {"a10_only": True})):
                pairs = fold_tier_pairs(tiers, character=ch, **kw)
                if not pairs:
                    continue
                bch, _pc = res._compute_codex_elo(pairs, warm=strengths)
                bch.pop(SKIP_ID, None)
                if bch:
                    bracket_elo[f"{prefix}char:{ch}{suffix}"] = bch
        for pc in _ELO_PLAYER_COUNTS:
            pkey = f"{prefix}pl:{pc}"
            bp, pstr = res._compute_codex_elo(
                fold_tier_pairs(tiers, players=pc), warm=strengths
            )
            skip_by_bracket[f"pl:{pc}"] = bp.pop(SKIP_ID, None)
            bracket_elo[pkey] = bp
            for name, min_band in _ELO_SKILL_FITS:
                bs, _ps = res._compute_codex_elo(
                    fold_tier_pairs(
                        tiers, players=pc, a10_only=True, min_band=min_band
                    ),
                    warm=pstr or strengths,
                )
                skip_by_bracket[f"pl:{pc}:{name}"] = bs.pop(SKIP_ID, None)
                if bs:
                    bracket_elo[f"{pkey}:{name}"] = bs
            for ver in cube_versions():
                bv, _pv = res._compute_codex_elo(
                    fold_tier_pairs(tiers, players=pc, version=ver),
                    warm=pstr or strengths,
                )
                bv.pop(SKIP_ID, None)
                if bv:
                    bracket_elo[f"{pkey}:ver:{ver}"] = bv
            for ch in sorted(present & official_chars if official_chars else present):
                for suffix, kw in (("", {}), (":a10", {"a10_only": True})):
                    pairs = fold_tier_pairs(tiers, players=pc, character=ch, **kw)
                    if not pairs:
                        continue
                    bch, _pc = res._compute_codex_elo(pairs, warm=pstr or strengths)
                    bch.pop(SKIP_ID, None)
                    if bch:
                        bracket_elo[f"{pkey}:char:{ch}{suffix}"] = bch
        if skip_block is not None:
            skip_block["elo"] = elo.get(SKIP_ID)
            skip_block["elo_by_bracket"] = skip_by_bracket
            skip_block["elo_source"] = "fit"

    def _carry_family(etype: str, prior_map: dict, strength_key: str, prefix: str):
        if prior_strengths.get(strength_key):
            strengths_out[strength_key] = prior_strengths[strength_key]
        for eid, rating in prior_map.items():
            if eid in entities[etype]:
                entities[etype][eid]["elo"] = rating
        for key, val in prior["bracket"].items():
            family = key.split(":", 1)[0] if ":" in key else ""
            if (prefix and key.startswith(prefix)) or (
                not prefix and family in ("", "ver", "char", "pl")
            ):
                bracket_elo[key] = val

    ccon = _connect(build=True)
    try:
        try:
            skip_block: dict | None = dict(skip_screen_counts(ccon), elo=None)
        except Exception:
            skip_block = prior["skip"]
            logger.warning(
                "skip screen counts failed; carried the prior store's skip block",
                exc_info=True,
            )
        try:
            _fit_family(ccon, "cards", "choice_rows", "reward", "", skip_block)
        except Exception:
            _carry_family("cards", prior["base"], "reward", "")
            if skip_block is not None and prior["skip"]:
                skip_block["elo"] = prior["skip"].get("elo")
                skip_block["elo_by_bracket"] = prior["skip"].get("elo_by_bracket")
                skip_block["elo_source"] = "carried"
            logger.warning(
                "reward Elo fit failed; carried %d ratings forward from the prior store",
                len(prior["base"]),
                exc_info=True,
            )
        if relic_choices_available():
            try:
                _fit_family(
                    ccon, "relics", "relic_choice_rows", "relic_reward", "relics:", None
                )
            except Exception:
                _carry_family("relics", prior["relic"], "relic_reward", "relics:")
                logger.warning(
                    "relic Elo fit failed; carried %d ratings forward from the prior store",
                    len(prior["relic"]),
                    exc_info=True,
                )
    finally:
        # The materialized rows are ~1-2GB of scratch disk; nothing after
        # this point reads them and the upgrade fit wants the headroom.
        try:
            ccon.execute("DROP TABLE IF EXISTS choice_rows")
            ccon.execute("DROP TABLE IF EXISTS relic_choice_rows")
        except Exception:
            pass
        ccon.close()
    smith_cells: dict | None = None
    try:
        upg_tiers, smith_counts = smith_extract()
        upgrade_elo, upg_p = res._compute_codex_elo(
            fold_upgrade_pairs(upg_tiers), warm=prior_strengths.get("upgrade")
        )
        strengths_out["upgrade"] = {k: round(v, 5) for k, v in upg_p.items()}
        for eid, elo in upgrade_elo.items():
            upg = entities["cards"].get(eid, {}).get("upg")
            if upg is not None:
                upg["elo"] = elo
        for pc in _ELO_PLAYER_COUNTS:
            bu, pu = res._compute_codex_elo(
                fold_upgrade_pairs(upg_tiers, players=pc), warm=upg_p
            )
            bracket_elo[f"upg:pl:{pc}"] = bu
            for name, min_band in _ELO_SKILL_FITS:
                bs, _ps = res._compute_codex_elo(
                    fold_upgrade_pairs(
                        upg_tiers, players=pc, a10_only=True, min_band=min_band
                    ),
                    warm=pu or upg_p,
                )
                if bs:
                    bracket_elo[f"upg:pl:{pc}:{name}"] = bs
        for name, min_band in _ELO_SKILL_FITS:
            bs, _ps = res._compute_codex_elo(
                fold_upgrade_pairs(upg_tiers, a10_only=True, min_band=min_band),
                warm=upg_p,
            )
            if bs:
                bracket_elo[f"upg:{name}"] = bs
        official_chars = res._official_character_ids()
        upg_chars = {k[3] for k in upg_tiers if k[3]}
        upg_chars = upg_chars & official_chars if official_chars else upg_chars
        for base, pc in (
            ("upg:", None),
            *((f"upg:pl:{n}:", n) for n in _ELO_PLAYER_COUNTS),
        ):
            for ch in sorted(upg_chars):
                for suffix, kw in (("", {}), (":a10", {"a10_only": True})):
                    pairs = fold_upgrade_pairs(
                        upg_tiers, players=pc, character=ch, **kw
                    )
                    if not pairs:
                        continue
                    bch, _pc = res._compute_codex_elo(pairs, warm=upg_p)
                    if bch:
                        bracket_elo[f"{base}char:{ch}{suffix}"] = bch
        smith_cells = {
            cell: cards
            for cell, cards in smith_counts.items()
            if not official_chars or cell.rsplit("|", 1)[1] in official_chars
        }
    except Exception:
        for key, val in prior["bracket"].items():
            if key.startswith("upg:"):
                bracket_elo[key] = val
        if prior_strengths.get("upgrade"):
            strengths_out["upgrade"] = prior_strengths["upgrade"]
        for eid, elo in prior["upg"].items():
            upg = entities["cards"].get(eid, {}).get("upg")
            if upg is not None:
                upg["elo"] = elo
        logger.warning(
            "upgrade Elo fit failed; carried %d ratings forward from the prior store",
            len(prior["upg"]),
            exc_info=True,
        )
    if smith_cells is not None:
        try:
            _write_upgrade_store(smith_cells, data_through)
        except Exception:
            logger.warning("upgrade store write failed", exc_info=True)

    baselines = {}
    for etype, entries_ in entities.items():
        picks = sum(a["picks"] for a in entries_.values())
        wins = sum(a["wins"] for a in entries_.values())
        baselines[etype] = (wins / picks) if picks else 0.0

    store = {
        "entities": entities,
        "totals": totals,
        "baselines": baselines,
        "skip": skip_block,
        "elo_strengths": strengths_out,
        "bracket_elo": bracket_elo,
        "data_through": data_through,
    }
    import json as _json

    tmp = LAKE_DIR / (_ENTITY_STORE_NAME + ".tmp")
    tmp.write_text(_json.dumps(store, separators=(",", ":")))
    tmp.replace(LAKE_DIR / _ENTITY_STORE_NAME)
    logger.info(
        "lake entity store: %d cards / %d relics / %d potions (%d bytes)",
        len(entities["cards"]),
        len(entities["relics"]),
        len(entities["potions"]),
        (LAKE_DIR / _ENTITY_STORE_NAME).stat().st_size,
    )
    return store


_entity_store_cache: tuple[float, dict] | None = None


_ENTITY_CUBE_NAME = "entity_cube.json.gz"


def _cell_matches(
    cell: str,
    mode: str | None,
    player: str | None,
    skill: int | None,
    version: str | None,
) -> bool:
    """Whether one cube cell (mode|pc|a10|band|build_id) belongs to a parsed
    bracket — the community cube's fold conditions, shared so the entity
    cube folds identically."""
    parts = (cell or "").split("|")
    if len(parts) != 5:
        return False
    cmode, pc, a10, band, ver = parts
    if mode is not None and cmode != mode:
        return False
    if player is not None and pc != player:
        return False
    if skill is not None:
        if a10 != "1":
            return False
        try:
            if skill > 0 and int(band) < skill:
                return False
        except ValueError:
            return False
    if version is not None and ver != version:
        return False
    return True


def build_entity_cube(con=None) -> dict:
    """Per-cell entity pick/win counts for every type, plus per-cell run
    totals — the tier-list analogue of the community cube. Any mode x
    players x skill x version bracket folds from these cells at request
    time, which is what lets the tier pages compose mode with the other
    axes instead of one replacing the rest."""

    own = con is None
    if own:
        con = _connect(build=True)
    try:
        _prepare_sources(con, str(LAKE_DIR))
        _ensure_floor_curves(con)
        _ensure_potion_seats(con)
        runs_cells = {
            cell: [t, w, int(seats or t)]
            for cell, t, w, seats in con.execute(
                _CUBE_RUNS_SQL.format(lake=LAKE_DIR)
            ).fetchall()
        }
        types: dict[str, dict] = {}
        by_char: dict[str, dict] = {}
        for etype, table, col, floor_col in _CUBE_TABLES:
            per: dict[str, dict] = {}
            per_char: dict[str, dict] = {}
            # One scan yields both sections: the entity cells (summed over
            # characters) and the character axis that gives bracketed
            # by-character views a live source. Seat-set rows: the
            # character is the seat's own, and a 4P run is four seats.
            for cell, eid, ch, p_, w, n_exp, w_exp, exp_sum in con.execute(
                _cube_membership_sql(
                    col, table, floor_col, _membership_where(table, con)
                )
            ).fetchall():
                cur = per.setdefault(cell, {}).setdefault(eid, [0, 0, 0, 0, 0.0])
                cur[0] += p_
                cur[1] += w
                cur[2] += n_exp
                cur[3] += w_exp
                cur[4] = round(cur[4] + float(exp_sum or 0.0), 3)
                if ch:
                    per_char.setdefault(cell, {}).setdefault(eid, {})[ch] = [
                        p_,
                        w,
                        n_exp,
                        w_exp,
                        round(float(exp_sum or 0.0), 3),
                    ]
            types[etype] = per
            by_char[etype] = per_char
        wax: dict[str, dict] = {}
        if _relics_have_wax(con):
            for cell, eid, _ch, p_, w, _ne, _we, _es in con.execute(
                _cube_membership_sql(
                    "relic",
                    "relics",
                    _CUBE_TABLES[1][3],
                    _membership_where("relics", con, wax=True),
                )
            ).fetchall():
                cur = wax.setdefault(cell, {}).setdefault(eid, [0, 0])
                cur[0] += p_
                cur[1] += w
        card_levels: dict[str, dict] = {}
        for cell, eid, base_p, base_w, upg_p, upg_w in con.execute(
            _CUBE_CARD_LEVELS_SQL.format(lake=LAKE_DIR)
        ).fetchall():
            card_levels.setdefault(cell, {})[eid] = [
                int(base_p),
                int(base_w),
                int(upg_p),
                int(upg_w),
            ]
        relic_removed: dict[str, dict] | None = None
        if _relics_have_removed(con):
            relic_removed = {}
            for cell, eid, removed in con.execute(
                _CUBE_RELIC_REMOVED_SQL.format(lake=LAKE_DIR)
            ).fetchall():
                relic_removed.setdefault(cell, {})[eid] = int(removed)
        potion_used: dict[str, dict] = {}
        for cell, eid, used in con.execute(
            _CUBE_POTION_USED_SQL.format(used=_potion_used_rows())
        ).fetchall():
            potion_used.setdefault(cell, {})[eid] = used
        # Offer/pick counts per cell with the store's 3 act buckets
        # (floors.parquet acts are 0-based; least(act,2) = A1/A2/A3+), so
        # the metrics table's Pick% and per-act splits fold per bracket.
        # Cards from reward screens, relics from free relic screens.
        offers: dict[str, dict] = {"cards": {}, "relics": {}}
        offers_by_char: dict[str, dict] = {"cards": {}, "relics": {}}

        def _offer(etype, cell, ch, eid, bucket, offered, picked):
            slot = offers[etype].setdefault(cell, {}).setdefault(eid, {})
            cur = slot.setdefault(str(bucket), [0, 0])
            cur[0] += offered
            cur[1] += picked
            if ch:
                offers_by_char[etype].setdefault(cell, {}).setdefault(
                    ch, {}
                ).setdefault(eid, {})[str(bucket)] = [offered, picked]

        for cell, ch, eid, bucket, offered, picked in con.execute(
            f"""
            SELECT e.cell, coalesce(upper(c.character), ''), c.card,
              least(c.act, 2), count(*), count(*) FILTER (c.picked)
            FROM read_parquet('{LAKE_DIR}/card_choices.parquet') c
            JOIN cells e ON c.run_hash = e.run_hash
            GROUP BY 1, 2, 3, 4
            """
        ).fetchall():
            _offer("cards", cell, ch, eid, bucket, offered, picked)
        if relic_choices_available():
            seat_join, ch_expr = _seat_character_sql("r.run_hash", "r.player_idx")
            for cell, ch, eid, bucket, offered, picked in con.execute(
                f"""
                SELECT e.cell, {ch_expr}, r.relic, least(r.act, 2), count(*),
                  count(*) FILTER (r.picked)
                FROM read_parquet('{LAKE_DIR}/relic_choices.parquet') r
                JOIN cells e ON r.run_hash = e.run_hash
                {seat_join}
                WHERE {_FREE_RELIC_SCREEN.format(a="r")}
                  AND {_relic_option_guard(con, "r")}
                GROUP BY 1, 2, 3, 4
                """
            ).fetchall():
                _offer("relics", cell, ch, eid, bucket, offered, picked)
        shops: dict[str, dict] = {}
        if (LAKE_DIR / "shop_items.parquet").exists():
            shop_join, shop_exp = _exp_sql("s.run_hash", "s.floor")
            for cell, etype, eid, *counts in con.execute(
                _CUBE_SHOPS_SQL.format(
                    lake=LAKE_DIR, exp_join=shop_join, exp_expr=shop_exp
                )
            ).fetchall():
                shops.setdefault(cell, {}).setdefault(etype, {})[eid] = [
                    int(counts[0]),
                    int(counts[1]),
                    int(counts[2]),
                    int(counts[3]),
                    int(counts[4]),
                    float(counts[5] or 0.0),
                ]
        events: dict[str, dict] = {}
        ev_join, ev_exp = _exp_sql("c.run_hash", "c.floor")
        for cell, eid, oid, *counts in con.execute(
            _CUBE_EVENTS_SQL.format(
                lake=LAKE_DIR,
                events_src=_event_choices_src(LAKE_DIR),
                exp_join=ev_join,
                exp_expr=ev_exp,
            )
        ).fetchall():
            if eid and oid:
                events.setdefault(cell, {}).setdefault(eid, {})[oid] = [
                    int(counts[0]),
                    int(counts[1]),
                    int(counts[2]),
                    int(counts[3]),
                    float(counts[4] or 0.0),
                ]
        rest: dict[str, dict] = {}
        rest_join, rest_exp = _exp_sql("c.run_hash", "c.floor")
        for cell, choice, *counts in con.execute(
            _CUBE_REST_SQL.format(lake=LAKE_DIR, exp_join=rest_join, exp_expr=rest_exp)
        ).fetchall():
            rest.setdefault(cell, {})[choice] = [
                int(counts[0]),
                int(counts[1]),
                int(counts[2]),
                int(counts[3]),
                int(counts[4]),
                float(counts[5] or 0.0),
            ]
        data_through = str(
            con.execute(
                f"SELECT max(submitted_at) FROM read_parquet('{LAKE_DIR}/runs.parquet')"
            ).fetchone()[0]
        )
    finally:
        if own:
            con.close()
    cube = {
        "runs": runs_cells,
        "entities": types,
        "by_character": by_char,
        "relic_removed": relic_removed,
        "offers": offers,
        "offers_by_character": offers_by_char,
        "wax": wax,
        "card_levels": card_levels,
        "potion_used": potion_used,
        "shops": shops,
        "events": events,
        "rest": rest,
        "data_through": data_through,
    }
    import gzip as _gzip
    import json as _json

    tmp = LAKE_DIR / (_ENTITY_CUBE_NAME + ".tmp")
    with _gzip.open(tmp, "wt", encoding="utf-8") as f:
        f.write(_json.dumps(cube, separators=(",", ":")))
    tmp.replace(LAKE_DIR / _ENTITY_CUBE_NAME)
    logger.info(
        "lake entity cube: %d run cells, %d bytes gz",
        len(runs_cells),
        (LAKE_DIR / _ENTITY_CUBE_NAME).stat().st_size,
    )
    return cube


_compact_cube_cache: tuple[tuple[float, int], object] | None = None
_compact_cube_failed: tuple[tuple[float, int], float] | None = None
_COMPACT_RETRY_SECONDS = 60.0
_COMPACT_WAIT_SECONDS = 20.0
_compact_load_started: float | None = None
_compact_cube_lock = threading.Lock()


def _file_sig(path: Path):
    st = path.stat()
    return (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _compact_entity_cube():
    """(signature, CompactCube) for the entity cube on disk, or None. The
    columnar build lives on disk and every worker memory-maps the same
    one (see lake_cube). The signature changes with any replacement of
    the file, timestamp-preserving copies included. While a new cube
    loads, after it fails (retried at most once a minute), or while the
    file is briefly missing, callers get the previous cube under its own
    signature; with no previous cube they wait a bounded time."""
    global _compact_cube_cache, _compact_cube_failed, _compact_load_started
    import time as _time

    path = LAKE_DIR / _ENTITY_CUBE_NAME
    hit = _compact_cube_cache
    try:
        sig = _file_sig(path)
    except OSError:
        return hit
    if hit is not None and hit[0] == sig:
        return hit
    if hit is not None:
        acquired = _compact_cube_lock.acquire(blocking=False)
    else:
        started = _compact_load_started
        wait = _COMPACT_WAIT_SECONDS
        if started is not None:
            wait = started + _COMPACT_WAIT_SECONDS - _time.monotonic()
        if wait > 0:
            acquired = _compact_cube_lock.acquire(timeout=wait)
        else:
            acquired = _compact_cube_lock.acquire(blocking=False)
    if not acquired:
        return hit
    try:
        hit = _compact_cube_cache
        if hit is not None and hit[0] == sig:
            return hit
        failed = _compact_cube_failed
        if (
            failed is not None
            and failed[0] == sig
            and _time.monotonic() - failed[1] < _COMPACT_RETRY_SECONDS
        ):
            return hit
        _compact_load_started = _time.monotonic()
        try:
            from . import lake_cube

            cube = lake_cube.open_for(path, LAKE_DIR)
        except Exception:
            logger.warning("entity cube load failed", exc_info=True)
            _compact_cube_failed = (sig, _time.monotonic())
            return hit
        finally:
            _compact_load_started = None
        _compact_cube_cache = (sig, cube)
        return _compact_cube_cache
    finally:
        _compact_cube_lock.release()


def entity_cube_data_through() -> str | None:
    hit = _compact_entity_cube()
    return hit[1].data_through if hit else None


_fold_cache: dict[tuple[str, str], tuple[float, dict | None]] = {}
_fold_cache_lock = threading.Lock()


def _fold_cache_put(key, val) -> None:
    # Evict oldest entries instead of wiping the dict: a wholesale clear
    # past the cap stampeded every hot bracket back through a full cube
    # fold at once (2026-09-01 perf survey).
    with _fold_cache_lock:
        while len(_fold_cache) >= 512:
            _fold_cache.pop(next(iter(_fold_cache)))
        _fold_cache[key] = val


def _cube_sig():
    hit = _compact_entity_cube()
    return hit[0] if hit else None


class _CubeUnavailable(Exception):
    pass


def _loaded_cube():
    hit = _compact_entity_cube()
    if hit is None:
        raise _CubeUnavailable
    _in_fold.cube_sig = hit[0]
    return hit[1]


_fold_inflight: dict[tuple[str, str], tuple] = {}
_fold_pool = None
_fold_pool_lock = threading.Lock()
_in_fold = threading.local()


_fold_scratch = threading.local()


@contextlib.contextmanager
def uncached_folds():
    """Folds this thread asks for inside the block are answered from the
    fold cache when present but never added to it, so a bulk caller does
    not push the hot folds out of the 512-entry cache."""
    _fold_scratch.on = True
    try:
        yield
    finally:
        _fold_scratch.on = False


def _fold_executor():
    global _fold_pool
    if _fold_pool is None:
        with _fold_pool_lock:
            if _fold_pool is None:
                from concurrent.futures import ThreadPoolExecutor

                _fold_pool = ThreadPoolExecutor(
                    max_workers=2, thread_name_prefix="cube-fold"
                )
    return _fold_pool


def _cached_fold(key: tuple[str, str], compute):
    """One fold per key per cube generation in each worker. Concurrent
    requests for a key share one future, so they get the owner's result
    or error instead of computing again, and every fold runs on the same
    two threads: numpy temporaries freed by a request thread stay in that
    thread's malloc arena, so folds spread over the whole request pool
    held gigabytes after a post-pull burst. A cube that failed to load is
    never cached as an empty fold."""
    sig = _cube_sig()
    if sig is None:
        return None
    local = _fold_cache.get(key)
    if local is not None and local[0] == sig:
        return local[1]
    keep = not getattr(_fold_scratch, "on", False)
    if getattr(_in_fold, "active", False):
        return _run_fold(key, sig, compute, keep)
    with _fold_cache_lock:
        local = _fold_cache.get(key)
        if local is not None and local[0] == sig:
            return local[1]
        running = _fold_inflight.get(key)
        if running is None or running[0] != sig:
            future = _fold_executor().submit(_run_fold, key, sig, compute, keep)
            _fold_inflight[key] = (sig, future)
        else:
            future = running[1]
    return future.result()


def _run_fold(key: tuple[str, str], sig, compute, keep: bool = True):
    nested = getattr(_in_fold, "active", False)
    outer_sig = getattr(_in_fold, "cube_sig", None)
    _in_fold.active = True
    _in_fold.cube_sig = None
    try:
        fold = compute()
    except _CubeUnavailable:
        return None
    else:
        used = _in_fold.cube_sig
        if keep and (used is None or used == sig):
            _fold_cache_put(key, (sig, fold))
        return fold
    finally:
        _in_fold.active = nested
        _in_fold.cube_sig = outer_sig
        if not nested:
            with _fold_cache_lock:
                running = _fold_inflight.get(key)
                if running is not None and running[0] == sig:
                    _fold_inflight.pop(key, None)


def entity_bracket_fold(entity_type: str, bracket: str) -> dict | None:
    """Cached fold: the entity detail page reads ~40 brackets per request
    and every entity shares the same folds, so cache per (type, bracket)
    keyed on the cube file's mtime."""
    return _cached_fold(
        (entity_type, bracket),
        lambda: _entity_bracket_fold_uncached(entity_type, bracket),
    )


def entity_character_fold(entity_type: str, bracket: str) -> dict | None:
    """{eid: {CHARACTER: [picks, wins, n_exp, wins_exp, exp_sum]}} folded
    from the cube's character axis for one bracket, cached like
    entity_bracket_fold. Official characters only. None until a cube with
    the axis is published or for unfoldable brackets."""
    return _cached_fold(
        (f"char:{entity_type}", bracket),
        lambda: _official_characters_only(
            _entity_character_fold_uncached(entity_type, bracket)
        ),
    )


def _official_characters_only(fold: dict | None) -> dict | None:
    from .run_entity_stats import _official_character_ids

    official = _official_character_ids()
    if not fold or not official:
        return fold
    return {
        eid: {ch: v for ch, v in chars.items() if ch.upper() in official}
        for eid, chars in fold.items()
    }


def _entity_character_fold_uncached(entity_type: str, bracket: str) -> dict | None:
    parsed = _parse_lake_bracket(bracket)
    if parsed is None:
        return None
    from . import lake_cube

    return lake_cube.character_fold(_loaded_cube(), entity_type, parsed)


def entity_character_offers_fold(
    entity_type: str, bracket: str, character: str
) -> dict | None:
    """{eid: {offered, picked, off_act, pick_act}} for one character's
    seats in one bracket, from the cube's offers_by_character section.
    None until a cube with that section is published or for unfoldable
    brackets."""
    return _cached_fold(
        (f"offers:{entity_type}:{character}", bracket),
        lambda: _entity_character_offers_fold_uncached(entity_type, bracket, character),
    )


def _entity_character_offers_fold_uncached(
    entity_type: str, bracket: str, character: str
) -> dict | None:
    parsed = _parse_lake_bracket(bracket)
    if parsed is None:
        return None
    from . import lake_cube

    return lake_cube.character_offers_fold(
        _loaded_cube(), entity_type, parsed, character
    )


def cube_has_character_offers() -> bool:
    hit = _compact_entity_cube()
    return bool(hit and hit[1].has_character_offers)


def cube_versions(min_runs: int = 500, limit: int = 8) -> list[str]:
    """Game versions present in the entity cube with at least min_runs
    eligible runs, newest first. The detail page's version picker reads
    this now that the snapshot's version list is frozen."""
    return list(
        _cached_fold(
            ("meta", f"versions:{min_runs}:{limit}"),
            lambda: _cube_versions_uncached(min_runs, limit),
        )
        or []
    )


def _cube_versions_uncached(min_runs: int, limit: int) -> list[str]:
    counts = _loaded_cube().versions()
    import re as _re

    def _natural(v: str) -> list[int]:
        return [int(x) for x in _re.findall(r"\d+", v)]

    vs = [v for v, n in counts.items() if n >= min_runs]
    return sorted(vs, key=_natural, reverse=True)[:limit]


def _entity_bracket_fold_uncached(entity_type: str, bracket: str) -> dict | None:
    """Fold the entity cube for one bracket (any mode x players x skill x
    version combination): {"entries": {id: [picks, wins, n_exp, wins_exp,
    exp_sum]}, "offers", "wax", "used", "total_runs", "total_wins",
    "total_seats", "data_through"}. None for unknown brackets or a missing
    cube (callers fall back to the snapshot's fixed buckets)."""
    parsed = _parse_lake_bracket(bracket)
    if parsed is None:
        return None
    from . import lake_cube

    return lake_cube.bracket_fold(_loaded_cube(), entity_type, parsed)


def _section_fold(name: str, bracket: str, width: int, nested: bool) -> dict | None:
    """Cached fold of one cube section (shops / events / rest) for a
    bracket: {"rows": ..., "total_runs", "total_wins", "total_seats"}.
    Nested sections ({cell: {group: {id: counts}}}) fold to
    {group: {id: counts}}, flat ones to {id: counts}."""
    return _cached_fold(
        (f"section:{name}", bracket),
        lambda: _section_fold_uncached(name, bracket, width, nested),
    )


def _section_fold_uncached(
    name: str, bracket: str, width: int, nested: bool
) -> dict | None:
    parsed = _parse_lake_bracket(bracket)
    if parsed is None:
        return None
    from . import lake_cube

    return lake_cube.section_fold(_loaded_cube(), name, parsed, width, nested)


def shop_bracket_fold(bracket: str) -> dict | None:
    """{etype: {id: [seen, bought, wins_bought, n_exp, wins_exp, exp_sum]}}
    for one bracket, with the bracket totals."""
    return _section_fold("shops", bracket, 6, nested=True)


def event_bracket_fold(bracket: str) -> dict | None:
    """{event: {option: [chosen, wins, n_exp, wins_exp, exp_sum]}} for one
    bracket, with the bracket totals."""
    return _section_fold("events", bracket, 5, nested=True)


def campfire_bracket_fold(bracket: str) -> dict | None:
    """{choice: [chosen, wins, low_hp, n_exp, wins_exp, exp_sum]} for one
    bracket, with the bracket totals."""
    return _section_fold("rest", bracket, 6, nested=False)


_UPGRADE_STORE_NAME = "upgrade_store.json"


def _write_upgrade_store(cells: dict, data_through) -> None:
    import json as _json

    tmp = LAKE_DIR / (_UPGRADE_STORE_NAME + ".tmp")
    tmp.write_text(
        _json.dumps(
            {"cells": cells, "data_through": data_through}, separators=(",", ":")
        )
    )
    tmp.replace(LAKE_DIR / _UPGRADE_STORE_NAME)
    logger.info(
        "lake upgrade store: %d cells (%d bytes)",
        len(cells),
        (LAKE_DIR / _UPGRADE_STORE_NAME).stat().st_size,
    )


_upgrade_store_cache: tuple[float, dict] | None = None
_upgrade_store_lock = threading.Lock()


def upgrade_store_disk_mtime() -> float | None:
    try:
        return (LAKE_DIR / _UPGRADE_STORE_NAME).stat().st_mtime
    except OSError:
        return None


def upgrade_store_with_mtime() -> tuple[float, dict] | None:
    """Mtime-cached load of the Smith counts the entity store stage writes,
    or None, reloaded by one thread per worker like the encounter store."""
    global _upgrade_store_cache
    try:
        path = LAKE_DIR / _UPGRADE_STORE_NAME
        if not path.exists():
            return None
        mtime = path.stat().st_mtime
        hit = _upgrade_store_cache
        if hit and hit[0] == mtime:
            return hit
        if _reload_backing_off(
            "upgrade store", mtime
        ) or not _upgrade_store_lock.acquire(blocking=not hit):
            return hit
        try:
            if _upgrade_store_cache and _upgrade_store_cache[0] == mtime:
                return _upgrade_store_cache
            import json

            try:
                store = json.loads(path.read_text())
            except Exception:
                _reload_failure("upgrade store", mtime)
                return hit
            _upgrade_store_cache = (mtime, store)
            return _upgrade_store_cache
        finally:
            _upgrade_store_lock.release()
    except Exception:
        logger.warning("upgrade store load failed", exc_info=True)
        return None


def fold_smith_counts(
    cells: dict[str, dict[str, list[int]]],
    mode: str | None = None,
    players: str | None = None,
    skill: int | None = None,
    character: str | None = None,
) -> dict[str, list[int]]:
    """{card: [smiths, wins]} over the cells inside one bracket: a game
    mode, a party size ("1".."4", 4 meaning four or more), a skill tier
    (0 = A10, 1-3 = the win-rate bands at A10) and a seat character."""
    out: dict[str, list[int]] = {}
    for cell, cards in cells.items():
        cmode, pc, a10, band, ch = cell.split("|")
        if mode is not None and cmode != mode:
            continue
        if players is not None and pc != players:
            continue
        if skill is not None and (a10 != "1" or int(band) < skill):
            continue
        if character is not None and ch != character:
            continue
        for card, (n, w) in cards.items():
            acc = out.setdefault(card, [0, 0])
            acc[0] += n
            acc[1] += w
    return out


_ENCOUNTER_STORE_NAME = "encounter_store.json"


def _encounter_blob_keys(cell: str, recent: frozenset[str]) -> list[str]:
    """The encounter-blob bracket keys one cube cell contributes to,
    mirroring encounter_stats.new_accumulator: the 9 content brackets
    (mode is not an encounter axis — 'all' spans every mode), ver:<v> for
    recent versions, and <bracket>:<v> composites. Skill brackets are
    A10-gated and cumulative (wr30 includes the wr50/wr75 cohorts), the
    same fold rule the community cube uses."""
    parts = (cell or "").split("|")
    if len(parts) != 5:
        return []
    _mode, pc, a10, band, ver = parts
    keys = ["all"]
    pkey = {"1": "solo", "2": "2p", "3": "3p", "4": "4p"}.get(pc)
    if pkey:
        keys.append(pkey)
    if a10 == "1":
        keys.append("a10")
        try:
            b = int(band or 0)
        except ValueError:
            b = 0
        if b >= 1:
            keys.append("wr30")
        if b >= 2:
            keys.append("wr50")
        if b >= 3:
            keys.append("wr75")
    if ver in recent:
        composites = [f"{k}:{ver}" for k in keys if k != "all"]
        keys.append(f"ver:{ver}")
        keys.extend(composites)
    return keys


def _scoped(scope: str, keys: list[str]) -> list[str]:
    return [scope] + [f"{scope}|{k}" for k in keys if k != "all"]


def _encounter_scope_keys(
    cell: str, recent: frozenset[str], dominion: str | None = None
) -> list[str]:
    """The base keys plus the same keys under the run's game mode
    ("mode:dread|solo:v0.113.1") and, for a Dread fight whose act boss is
    known, under that boss's dominion ("dom:AEONGLASS_BOSS|solo")."""
    from .game_modes import is_game_mode

    keys = _encounter_blob_keys(cell, recent)
    if not keys:
        return []
    mode = cell.split("|", 1)[0]
    out = list(keys)
    if is_game_mode(mode):
        out.extend(_scoped(f"mode:{mode}", keys))
    if dominion and mode == "dread":
        out.extend(_scoped(f"dom:{dominion}", keys))
    return out


def encounter_store_key(
    bracket: str | None,
    build_id: str | None,
    game_mode: str | None = None,
    dominion: str | None = None,
) -> str:
    if build_id and bracket and bracket != "all":
        base = f"{bracket}:{build_id}"
    elif build_id:
        base = f"ver:{build_id}"
    else:
        base = bracket or "all"
    scope = (
        f"dom:{dominion}" if dominion else f"mode:{game_mode}" if game_mode else None
    )
    if scope is None:
        return base
    return scope if base == "all" else f"{scope}|{base}"


# A (encounter, act, room_type) row needs this many appearances in the ALL
# bracket to exist at all. Structurally weird runs (custom games starting at
# a later act put that act's boss in their first act array) created ghost
# rows like a 16-sample act-1 Aeonglass next to its 111k-sample act-3 row;
# a triple that's noise globally is a ghost everywhere, so it's dropped
# from every bracket, while legitimately small rows in niche brackets
# survive (ruling 2026-08-28).
_ENCOUNTER_ROW_MIN_ALL = 50


def _prune_ghost_rows(accs: dict[str, dict]) -> None:
    all_totals: dict[tuple, int] = {}
    for (enc, act, rt, _ch, _mp), vals in (accs.get("all") or {}).items():
        k = (enc, act, rt)
        all_totals[k] = all_totals.get(k, 0) + vals[0]
    ghosts = {k for k, t in all_totals.items() if t < _ENCOUNTER_ROW_MIN_ALL}
    if not ghosts:
        return
    for cells in accs.values():
        for ck in [k for k in cells if (k[0], k[1], k[2]) in ghosts]:
            del cells[ck]


def build_encounter_store(con=None) -> dict:
    """Per-bracket encounter-stats blob from the lake, in encounter_stats'
    finalized snapshot shape ({key: {"version": N, "cells": [[enc, act,
    room_type, character, mp, total, fatal, dmg, turns, abandoned], ...]}})
    so get_encounter_stats can rollup() from it unchanged. floor_events rows
    carry the walk's exact semantics (per-location party damage summed to
    the room, 1-based acts, prefix-stripped encounter ids). A fatal is a
    visited room whose encounter matches the run's killer on a loss that
    wasn't abandoned; an abandon in that fight counts as abandoned instead.

    A Dread act runs under the dominion of its boss (the second boss when
    the act has two), and the run file only names a boss the run reached,
    so a dominion slice holds the pre-boss fights of acts that were cleared
    up to the boss and can never hold the fight a run died in."""
    from . import encounter_stats as es

    own = con is None
    if own:
        con = _connect(build=True)
    try:
        _prepare_sources(con, str(LAKE_DIR))
        # The version window must match the folds and the version pickers
        # (cube_versions: release-shaped, >=500 runs, natural-sorted).
        # Recency over raw build_ids let beta builds and stragglers crowd
        # out real versions — every version still gets submissions daily,
        # so max(submitted_at) is a near-tie across all of them. Reads the
        # previous cycle's cube (this store builds before the cube in the
        # cycle); a brand-new version appears one cycle later.
        recent = frozenset(cube_versions())
        rows = con.execute(
            f"""
            WITH act_boss AS (
              SELECT fb.run_hash, fb.act,
                arg_max(fb.encounter, fb.floor_idx) AS boss
              FROM read_parquet('{LAKE_DIR}/floor_events.parquet') fb
              SEMI JOIN (
                SELECT run_hash FROM cells
                WHERE lower(coalesce(game_mode, 'standard')) = 'dread'
              ) d ON d.run_hash = fb.run_hash
              WHERE fb.room_type = 'boss' AND fb.encounter IS NOT NULL
                AND fb.encounter <> ''
              GROUP BY 1, 2
            )
            SELECT f.encounter, f.act, f.room_type, upper(e.character) AS ch,
              CASE WHEN coalesce(e.player_count, 1) > 1
                   THEN 'multi' ELSE 'solo' END AS mp,
              e.cell,
              CASE WHEN f.room_type <> 'boss'
                    AND lower(coalesce(e.game_mode, 'standard')) = 'dread'
                   THEN b.boss END AS dom,
              count(*) AS total,
              count(*) FILTER (
                NOT e.win AND NOT coalesce(e.was_abandoned, false)
                AND e.killed_by_encounter = f.encounter
              ) AS fatal,
              sum(coalesce(f.damage_taken, 0)) AS dmg,
              sum(coalesce(f.turns, 0)) AS turns,
              count(*) FILTER (
                coalesce(e.was_abandoned, false)
                AND e.killed_by_encounter = f.encounter
              ) AS abandoned
            FROM read_parquet('{LAKE_DIR}/floor_events.parquet') f
            JOIN cells e ON f.run_hash = e.run_hash
            LEFT JOIN act_boss b ON b.run_hash = f.run_hash AND b.act = f.act
            WHERE f.room_type IN ('monster', 'elite', 'boss')
              AND f.encounter IS NOT NULL AND f.encounter <> ''
              AND f.act BETWEEN 1 AND 3
            GROUP BY 1, 2, 3, 4, 5, 6, 7
            """
        ).fetchall()
        data_through = str(
            con.execute(
                f"SELECT max(submitted_at) FROM read_parquet('{LAKE_DIR}/runs.parquet')"
            ).fetchone()[0]
        )
    finally:
        if own:
            con.close()

    accs: dict[str, dict] = {}
    for enc, act, rt, ch, mp, cell, dom, t, fa, d, tu, ab in rows:
        ck = (enc, act, rt, ch, mp)
        for key in _encounter_scope_keys(cell, recent, dom):
            cells = accs.setdefault(key, {})
            cur = cells.get(ck)
            if cur is None:
                cells[ck] = [t, fa, float(d or 0), float(tu or 0), ab]
            else:
                cur[0] += t
                cur[1] += fa
                cur[2] += float(d or 0)
                cur[3] += float(tu or 0)
                cur[4] += ab
    _prune_ghost_rows(accs)
    store: dict = {
        key: {
            "version": es.ENCOUNTER_VERSION,
            "cells": [
                [enc, act, rt, ch, mp, t, fa, round(d, 1), round(tu, 1), ab]
                for (enc, act, rt, ch, mp), (t, fa, d, tu, ab) in cells.items()
            ],
        }
        for key, cells in accs.items()
    }
    store["data_through"] = data_through
    import json as _json

    tmp = LAKE_DIR / (_ENCOUNTER_STORE_NAME + ".tmp")
    tmp.write_text(_json.dumps(store, separators=(",", ":")))
    tmp.replace(LAKE_DIR / _ENCOUNTER_STORE_NAME)
    logger.info(
        "lake encounter store: %d bracket keys, %d bytes",
        len(accs),
        (LAKE_DIR / _ENCOUNTER_STORE_NAME).stat().st_size,
    )
    return store


_encounter_store_cache: tuple[float, dict] | None = None


_encounter_store_lock = threading.Lock()


def encounter_store_with_mtime() -> tuple[float, dict] | None:
    """Mtime-cached load of the ingest-built encounter store, or None,
    reloaded by one thread per worker like entity_store_with_mtime."""
    global _encounter_store_cache
    try:
        path = LAKE_DIR / _ENCOUNTER_STORE_NAME
        if not path.exists():
            return None
        mtime = path.stat().st_mtime
        hit = _encounter_store_cache
        if hit and hit[0] == mtime:
            return hit
        if _reload_backing_off(
            "encounter store", mtime
        ) or not _encounter_store_lock.acquire(blocking=not hit):
            return hit
        try:
            if _encounter_store_cache and _encounter_store_cache[0] == mtime:
                return _encounter_store_cache
            import json

            try:
                store = json.loads(path.read_text())
            except Exception:
                _reload_failure("encounter store", mtime)
                return hit
            _encounter_store_cache = (mtime, store)
            return _encounter_store_cache
        finally:
            _encounter_store_lock.release()
    except Exception:
        logger.warning("encounter store load failed", exc_info=True)
        return None


_entity_store_lock = threading.Lock()
_reload_failed: dict[str, tuple[float, float]] = {}
_RELOAD_RETRY_SECONDS = 60.0


def _reload_backing_off(name: str, mtime: float) -> bool:
    import time as _time

    failed = _reload_failed.get(name)
    return (
        failed is not None
        and failed[0] == mtime
        and _time.monotonic() - failed[1] < _RELOAD_RETRY_SECONDS
    )


def _reload_failure(name: str, mtime: float) -> None:
    import time as _time

    logger.warning("%s load failed", name, exc_info=True)
    _reload_failed[name] = (mtime, _time.monotonic())


def entity_store_with_mtime() -> tuple[float, dict] | None:
    """Mtime-cached load of the ingest-built entity store, or None. One
    thread per worker parses a new generation; the rest keep serving the
    previous copy meanwhile (they only wait when there is none)."""
    global _entity_store_cache
    try:
        path = LAKE_DIR / _ENTITY_STORE_NAME
        if not path.exists():
            return None
        mtime = path.stat().st_mtime
        hit = _entity_store_cache
        if hit and hit[0] == mtime:
            return hit
        if _reload_backing_off("entity store", mtime) or not _entity_store_lock.acquire(
            blocking=not hit
        ):
            return hit
        try:
            if _entity_store_cache and _entity_store_cache[0] == mtime:
                return _entity_store_cache
            import json

            try:
                store = json.loads(path.read_text())
            except Exception:
                _reload_failure("entity store", mtime)
                return hit
            _entity_store_cache = (mtime, store)
            return _entity_store_cache
        finally:
            _entity_store_lock.release()
    except Exception:
        logger.warning("entity store load failed", exc_info=True)
        return None


def entity_store_disk_mtime() -> float | None:
    try:
        return (LAKE_DIR / _ENTITY_STORE_NAME).stat().st_mtime
    except OSError:
        return None


def entity_cube_disk_sig() -> tuple | None:
    try:
        return _file_sig(LAKE_DIR / _ENTITY_CUBE_NAME)
    except OSError:
        return None


def community_source_mtime(bracket: str | None, loaded: bool) -> float | None:
    """Mtime of the file community_payload(bracket) answers from: the one
    on disk, or with `loaded` the copy this worker holds after reading it.
    None for a bracket the lake cannot fold or a missing file."""
    plain = _parse_lake_bracket(bracket) == (None, None, None, None)
    if loaded:
        if community_payload(bracket) is None:
            return None
        hit = _payload_cache.get("all") if plain else _cube_cache
        return hit[0] if hit else None
    try:
        name = _PAYLOAD_PATH_NAME if plain else _CUBE_PATH_NAME
        return (LAKE_DIR / name).stat().st_mtime
    except OSError:
        return None


def entity_cube_loaded_sig() -> tuple | None:
    """Signature of the cube this worker folds from, without loading one."""
    hit = _compact_cube_cache
    return hit[0] if hit else None


def skip_summary() -> dict | None:
    """The reward-screen SKIP block from the entity store: fitted Elo plus
    screen totals and act buckets. Serves the scores endpoint's opt-in
    "SKIP" pseudo-entry; None until a store with the block is published."""
    hit = entity_store_with_mtime()
    if not hit:
        return None
    blk = hit[1].get("skip")
    return dict(blk) if blk else None


_SKILL_BRACKET_NAMES = {0: "a10", 1: "wr30", 2: "wr50", 3: "wr75"}


def bracket_elo_for(
    bracket: str | None, entity_type: str = "cards", character: str | None = None
) -> dict | None:
    """Per-bracket Elo map for a lake bracket: the skill component's fit
    when the bracket has one (a10/wr30/wr50/wr75, alone or composite),
    else the game version's fit for version brackets. A player-count part
    reads that party size's own fits (alone, with a skill part, a version
    or a character) once the store carries them; "upg" maps hold the
    upgrade Elo of player-count brackets. None otherwise — callers then
    fall back to the all-runs Elo. An entity absent from a returned map is
    below the head-to-head floor in that slice. Card maps sit under the
    bare bracket key, relic maps under "relics:<key>"."""
    parsed = _parse_lake_bracket(bracket)
    if not parsed:
        return None
    hit = entity_store_with_mtime()
    if not hit:
        return None
    bmap = hit[1].get("bracket_elo") or {}
    prefix = "" if entity_type == "cards" else f"{entity_type}:"
    _mode, player, skill, version = parsed
    base, miss = prefix, None
    if player is not None and f"{prefix}pl:{player}" in bmap:
        base, miss = f"{prefix}pl:{player}:", {}
    if character:
        ch = character.upper()
        if skill is not None:
            a10 = bmap.get(f"{base}char:{ch}:a10")
            if a10:
                return a10
        return bmap.get(f"{base}char:{ch}") or miss
    if skill is not None:
        return bmap.get(f"{base}{_SKILL_BRACKET_NAMES[skill]}") or miss
    if miss is not None:
        own = bmap[f"{prefix}pl:{player}"]
        return (version and bmap.get(f"{base}ver:{version}")) or own
    if version is not None:
        return bmap.get(f"{prefix}ver:{version}") or None
    return None


# ── Stats-summary core: the homepage numbers, from the lake ──────────────────


def _players_match(pc: int, players: str | None) -> bool:
    """The stats page's player-count filter against a run's party size,
    clamped to 4 the way _build_match clamps it (4 means four or more)."""
    if players is None:
        return True
    if players in ("single", "1"):
        return pc == 1
    if players == "4":
        return pc >= 4
    if players == "multi":
        return pc > 1
    return pc == int(players)


def _stats_core_results() -> list[tuple[dict, dict]]:
    """(filters, core-result) for every materialized stats combo, computed
    from one pass over the headline runs (_headline_eligible_sql, the same
    runs the community cube totals count): ascension 0-10, official
    characters, hidden/deleted runs out, runs abandoned early still in.
    characters[] is built without the character filter, win_rate rounded
    to one decimal."""
    from .runs_db_mongo import (
        ASCENSION_FILTER_COMBOS,
        HOT_FILTER_COMBOS,
        OFFICIAL_CHARACTERS,
        PLAYERS_FILTER_COMBOS,
    )

    con = _connect()
    try:
        con.execute(_headline_eligible_sql(LAKE_DIR))
        cells = con.execute(
            """
            SELECT coalesce(upper(r.character), '') AS ch,
              coalesce(r.ascension, 0)::INT AS asc,
              least(coalesce(r.player_count, 1), 4)::INT AS pc,
              count(*) AS n, count(*) FILTER (r.win) AS w,
              count(*) FILTER (r.was_abandoned) AS ab
            FROM eligible r
            GROUP BY 1, 2, 3
            """
        ).fetchall()
    finally:
        con.close()

    def pct(w: int, n: int) -> float:
        return round(w / n * 100, 1) if n > 0 else 0

    out: list[tuple[dict, dict]] = []
    # Canonical counting (ruling 2026-08-27): totals cover OFFICIAL
    # characters only, so every headline equals the sum of its character
    # table; abandons stay their own visible number, never folded into
    # losses; win_rate remains wins over total attempts.
    cells = [c for c in cells if c[0] in OFFICIAL_CHARACTERS]
    for f in [*HOT_FILTER_COMBOS, *ASCENSION_FILTER_COMBOS, *PLAYERS_FILTER_COMBOS]:
        char_f = f.get("character")
        asc_f = int(f["ascension"]) if "ascension" in f else None
        pl_f = f.get("players")
        filters = {
            "character": char_f,
            "win": None,
            "ascension": f.get("ascension"),
            "game_mode": None,
            "players": pl_f,
            "username": None,
        }
        rows = [
            c
            for c in cells
            if (char_f is None or c[0] == char_f)
            and (asc_f is None or c[1] == asc_f)
            and _players_match(c[2], pl_f)
        ]
        total = sum(c[3] for c in rows)
        if total == 0:
            out.append((f, {"total_runs": 0, "filters": filters}))
            continue
        wins = sum(c[4] for c in rows)
        abandoned = sum(c[5] for c in rows)
        no_char = [
            c
            for c in cells
            if (asc_f is None or c[1] == asc_f) and _players_match(c[2], pl_f)
        ]
        char_totals: dict[str, list[int]] = {}
        for c in no_char:
            rec = char_totals.setdefault(c[0], [0, 0, 0])
            rec[0] += c[3]
            rec[1] += c[4]
            rec[2] += c[5]
        asc_totals: dict[int, list[int]] = {}
        for c in rows:
            rec = asc_totals.setdefault(c[1], [0, 0, 0])
            rec[0] += c[3]
            rec[1] += c[4]
            rec[2] += c[5]
        out.append(
            (
                f,
                {
                    "total_runs": total,
                    "total_wins": wins,
                    "total_abandoned": abandoned,
                    "win_rate": pct(wins, total),
                    "filters": filters,
                    "characters": [
                        {
                            "character": ch,
                            "total": t,
                            "wins": w,
                            "abandoned": ab,
                            "win_rate": pct(w, t),
                        }
                        for ch, (t, w, ab) in sorted(
                            char_totals.items(), key=lambda kv: -kv[1][0]
                        )
                    ],
                    "ascensions": [
                        {
                            "level": a,
                            "total": t,
                            "wins": w,
                            "abandoned": ab,
                            "win_rate": pct(w, t),
                        }
                        for a, (t, w, ab) in sorted(asc_totals.items())
                    ],
                },
            )
        )
    return out


def refresh_stats_core() -> int:
    """Merge lake-computed core fields into every materialized stats doc,
    preserving the legacy deep tables until their own conversion. Sub-second
    where the Mongo aggregation chain took minutes and timed out."""
    from datetime import datetime, timezone

    from . import cache as app_cache
    from .runs_db_mongo import _filter_key, _summary_coll, seed_stats_counters

    coll = _summary_coll()
    written = 0
    deep: dict[str, dict] = {}
    if (os.environ.get("LAKE_DEEP_TABLES", "") or "").strip().lower() == "on":
        deep = deep_tables_by_key()
    for filters, result in _stats_core_results():
        key = _filter_key(**filters_compact(filters))
        if result.get("total_runs"):
            existing = coll.find_one({"_id": key}) or {}
            merged = {
                **existing,
                **result,
                **deep.get(key, {}),
                "_id": key,
                "updated_at": datetime.now(timezone.utc),
            }
        else:
            merged = {
                **result,
                "_id": key,
                "updated_at": datetime.now(timezone.utc),
            }
        coll.replace_one({"_id": key}, merged, upsert=True)
        cache_doc = {k: v for k, v in merged.items() if k not in ("_id", "updated_at")}
        try:
            app_cache.set_json(
                app_cache.stats_key(**filters_compact(filters)),
                cache_doc,
                ttl_seconds=app_cache.WARM_TTL_SECONDS,
            )
        except Exception:
            logger.warning("stats core redis warm failed", exc_info=True)
        if not filters_compact(filters):
            try:
                seed_stats_counters(result)
            except Exception:
                logger.warning("stats counters seed failed", exc_info=True)
        written += 1
    logger.info("lake stats core refreshed: %d combos", written)
    return written


def filters_compact(filters: dict) -> dict:
    """The sparse combo form the legacy key/cache helpers expect."""
    return {k: v for k, v in filters.items() if v is not None}


_DEEP_TABLES_NAME = "deep_tables.json"


def _parquet_columns(con, name: str) -> set[str]:
    res = con.execute(
        f"SELECT * FROM read_parquet('{LAKE_DIR}/{name}.parquet') LIMIT 0"
    )
    return {d[0] for d in res.description}


def _fold_deep(rows, char_f, asc_f, official, pl_f=None):
    """Sum grouped (character, ascension, party size, key, *counts) rows into
    one combo's {key: (counts...)} map. The official filter applies even
    unfiltered, matching get_stats' _build_match."""
    out: dict[str, list[int]] = {}
    for ch, a, pc, key, *counts in rows:
        if ch not in official:
            continue
        if char_f is not None and ch != char_f:
            continue
        if asc_f is not None and a != asc_f:
            continue
        if not _players_match(pc, pl_f):
            continue
        if key is None:
            continue
        rec = out.setdefault(key, [0] * len(counts))
        for i, c in enumerate(counts):
            rec[i] += c or 0
    return out


def build_deep_tables() -> int:
    """Per-combo deep item tables for the materialized stats docs, replacing
    the retired refresh_stats_summary aggregation (~80 min of Mongo doc
    scanning per refresh). Five grouped passes over the lake folded across
    the stats_core combos; refresh_stats_core merges the stored artifact
    when LAKE_DEEP_TABLES=on. Counting stays per player like the legacy
    per-player docs (item stats dedupe per run+player+item), except shop
    potion offers count once per run instead of once per party sibling."""
    import json as _json

    from .runs_db_mongo import (
        ASCENSION_FILTER_COMBOS,
        HOT_FILTER_COMBOS,
        OFFICIAL_CHARACTERS,
        PLAYERS_FILTER_COMBOS,
    )

    if not available():
        logger.info("deep tables skipped: lake incomplete")
        return 0
    runs_p = f"read_parquet('{LAKE_DIR}/runs.parquet')"
    excl_p = _excluded_runs_sql(LAKE_DIR)
    players_p = f"read_parquet('{LAKE_DIR}/players.parquet')"
    con = _connect(build=True)
    try:
        _ensure_choice_rows(con)
        deaths = con.execute(
            f"""
            SELECT coalesce(upper(r.character), '') AS ch,
              coalesce(r.ascension, 0)::INT AS a,
              least(coalesce(r.player_count, 1), 4)::INT AS pc,
              coalesce(r.killed_by_encounter, r.killed_by_event) AS kb,
              count(*) AS n
            FROM {runs_p} r
            ANTI JOIN {excl_p} x ON r.run_hash = x.run_hash
            WHERE r.ascension BETWEEN 0 AND 10
              AND NOT coalesce(r.win, false)
              AND NOT coalesce(try_cast(r.was_abandoned AS BOOLEAN), false)
              AND coalesce(r.killed_by_encounter, r.killed_by_event) IS NOT NULL
              -- The game stamps ENCOUNTER.NONE on deaths with no killer;
              -- counting it crowned "NONE" the deadliest encounter.
              AND coalesce(r.killed_by_encounter, r.killed_by_event)
                  NOT IN ('NONE', '')
            GROUP BY 1, 2, 3, 4
            """
        ).fetchall()
        picks = con.execute(
            f"""
            SELECT p.character AS ch, coalesce(r.ascension, 0)::INT AS a,
              least(coalesce(r.player_count, 1), 4)::INT AS pc,
              c.cid, count(*) AS offered, count(*) FILTER (c.picked) AS picked
            FROM choice_rows c
            JOIN {players_p} p
              ON c.run_hash = p.run_hash AND c.pidx = p.player_idx
            JOIN {runs_p} r ON c.run_hash = r.run_hash
            GROUP BY 1, 2, 3, 4
            """
        ).fetchall()

        def item_rows(table: str, col: str):
            return con.execute(
                f"""
                SELECT ch, a, pc, item, sum(copies)::BIGINT,
                  coalesce(sum(copies) FILTER (win), 0)::BIGINT,
                  coalesce(sum(copies) FILTER (NOT win), 0)::BIGINT,
                  count(*)::BIGINT, count(*) FILTER (win)::BIGINT
                FROM (
                  SELECT d.character AS ch, coalesce(r.ascension, 0)::INT AS a,
                    least(coalesce(r.player_count, 1), 4)::INT AS pc,
                    d.{col} AS item, d.run_hash, d.player_idx,
                    count(*) AS copies, bool_or(coalesce(r.win, false)) AS win
                  FROM read_parquet('{LAKE_DIR}/{table}.parquet') d
                  JOIN {runs_p} r ON d.run_hash = r.run_hash
                  ANTI JOIN {excl_p} x ON d.run_hash = x.run_hash
                  WHERE r.ascension BETWEEN 0 AND 10 AND d.{col} IS NOT NULL
                  GROUP BY 1, 2, 3, 4, d.run_hash, d.player_idx
                ) GROUP BY 1, 2, 3, 4
                """
            ).fetchall()

        cards = item_rows("deck", "card")
        relics = item_rows("relics", "relic")
        potions_owned = item_rows("potions", "potion")

        used = []
        if _potion_events_available() or "was_used" in _parquet_columns(con, "potions"):
            used = con.execute(
                f"""
                SELECT p.character AS ch, coalesce(r.ascension, 0)::INT AS a,
                  least(coalesce(r.player_count, 1), 4)::INT AS pc,
                  u.potion AS item, count(*)::BIGINT AS used
                FROM ({_potion_used_rows()}) u
                JOIN {players_p} p
                  ON u.run_hash = p.run_hash AND u.player_idx = p.player_idx
                JOIN {runs_p} r ON u.run_hash = r.run_hash
                ANTI JOIN {excl_p} x ON u.run_hash = x.run_hash
                WHERE r.ascension BETWEEN 0 AND 10
                GROUP BY 1, 2, 3, 4
                """
            ).fetchall()
        shop = []
        if (LAKE_DIR / "shop_potions.parquet").exists():
            shop = con.execute(
                f"""
                SELECT p.character AS ch, coalesce(r.ascension, 0)::INT AS a,
                  least(coalesce(r.player_count, 1), 4)::INT AS pc,
                  s.potion AS item, count(*) AS offered,
                  count(*) FILTER (s.was_picked)::BIGINT AS picked
                FROM read_parquet('{LAKE_DIR}/shop_potions.parquet') s
                JOIN {players_p} p
                  ON s.run_hash = p.run_hash AND s.player_idx = p.player_idx
                JOIN {runs_p} r ON s.run_hash = r.run_hash
                ANTI JOIN {excl_p} x ON s.run_hash = x.run_hash
                WHERE r.ascension BETWEEN 0 AND 10
                GROUP BY 1, 2, 3, 4
                """
            ).fetchall()
    finally:
        con.close()

    def pct(a: int, b: int) -> float:
        return round(a / b * 100, 1) if b > 0 else 0

    official = frozenset(OFFICIAL_CHARACTERS)
    combos = []
    for f in [*HOT_FILTER_COMBOS, *ASCENSION_FILTER_COMBOS, *PLAYERS_FILTER_COMBOS]:
        char_f = f.get("character")
        asc_f = int(f["ascension"]) if "ascension" in f else None
        pl_f = f.get("players")
        d = _fold_deep(deaths, char_f, asc_f, official, pl_f)
        pk = _fold_deep(picks, char_f, asc_f, official, pl_f)
        cd = _fold_deep(cards, char_f, asc_f, official, pl_f)
        rl = _fold_deep(relics, char_f, asc_f, official, pl_f)
        tables: dict = {
            "deadliest": [
                {"encounter": k, "count": v[0]}
                for k, v in sorted(d.items(), key=lambda kv: -kv[1][0])[:10]
            ],
            "pick_rates": [
                {
                    "card_id": k,
                    "offered": v[0],
                    "picked": v[1],
                    "pick_rate": pct(v[1], v[0]),
                }
                for k, v in sorted(pk.items(), key=lambda kv: -kv[1][0])
            ],
            "top_cards": [
                {
                    "card_id": k,
                    "count": v[0],
                    "in_wins": v[1],
                    "in_losses": v[2],
                    "total_runs_with": v[3],
                    "win_runs": v[4],
                }
                for k, v in sorted(cd.items(), key=lambda kv: -kv[1][0])
            ],
            "top_relics": [
                {
                    "relic_id": k,
                    "count": v[0],
                    "total_runs_with": v[3],
                    "win_runs": v[4],
                }
                for k, v in sorted(rl.items(), key=lambda kv: -kv[1][0])
            ],
        }
        if shop and used:
            po = _fold_deep(potions_owned, char_f, asc_f, official, pl_f)
            us = _fold_deep(used, char_f, asc_f, official, pl_f)
            sh = _fold_deep(shop, char_f, asc_f, official, pl_f)
            tables["top_potions"] = [
                {
                    "potion_id": k,
                    "offered": v[0],
                    "picked": v[1],
                    "used": us.get(k, [0])[0],
                    "total_runs_with": po.get(k, [0] * 5)[3],
                    "win_runs": po.get(k, [0] * 5)[4],
                    "pick_rate": pct(v[1], v[0]),
                }
                for k, v in sorted(sh.items(), key=lambda kv: -kv[1][0])
            ]
        combos.append({"filters": filters_compact({**f}), "tables": tables})

    doc = {"combos": combos}
    tmp = LAKE_DIR / (_DEEP_TABLES_NAME + ".tmp")
    tmp.write_text(_json.dumps(doc, separators=(",", ":")))
    tmp.replace(LAKE_DIR / _DEEP_TABLES_NAME)
    logger.info("deep tables stored: %d combos", len(combos))
    return len(combos)


_LEADERBOARD_NAME = "leaderboard.parquet"

_LEADERBOARD_SQL = """
WITH user_rate AS (
  SELECT lower(s.username) AS uname,
    count(*) FILTER (coalesce(try_cast(r.win AS BOOLEAN), false)) * 100.0
      / count(*) AS wr
  FROM read_parquet('{lake}/runs.parquet') r
  JOIN read_parquet('{lake}/run_scalars.parquet') s USING (run_hash)
  ANTI JOIN {unlisted} x
    ON r.run_hash = x.run_hash
  WHERE s.username IS NOT NULL AND s.username <> ''
    AND r.ascension BETWEEN 0 AND 10
    AND upper(r.character) IN {official}
  GROUP BY 1 HAVING count(*) >= {min_runs}
),
seats AS (
  SELECT r.*,
    CASE WHEN coalesce(r.player_count, 1) > 1
      THEN concat_ws('|', coalesce(r.seed, ''),
        coalesce(r.start_time::VARCHAR, ''), coalesce(r.run_time::VARCHAR, ''),
        r.player_count::VARCHAR)
      ELSE r.run_hash END AS run_key
  FROM read_parquet('{lake}/runs.parquet') r
),
gone AS (
  SELECT DISTINCT t.run_key
  FROM seats t
  JOIN {unlisted} x ON t.run_hash = x.run_hash
),
wins AS (
  SELECT r.run_hash, upper(r.character) AS character,
    coalesce(r.ascension, 0)::INT AS ascension,
    lower(coalesce(r.game_mode, 'standard')) AS game_mode,
    r.run_time, coalesce(r.player_count, 1)::INT AS player_count,
    s.floors_reached, s.deck_size, s.relic_count, s.username,
    r.submitted_at, r.build_id,
    coalesce(r.was_abandoned, false) AS was_abandoned,
    r.run_key, u.wr AS user_wr
  FROM seats r
  LEFT JOIN read_parquet('{lake}/run_scalars.parquet') s USING (run_hash)
  LEFT JOIN user_rate u ON lower(s.username) = u.uname
  ANTI JOIN gone g ON r.run_key = g.run_key
  WHERE coalesce(try_cast(r.win AS BOOLEAN), false)
    AND r.ascension BETWEEN 0 AND 10
),
parties AS (
  SELECT run_key,
    list({{'run_hash': run_hash, 'character': character,
      'username': username}} ORDER BY run_hash) AS party
  FROM wins WHERE player_count > 1 GROUP BY 1
)
SELECT w.*, p.party,
  CASE WHEN w.character IN {official} THEN row_number() OVER (
    PARTITION BY w.run_key, w.character IN {official}
    ORDER BY (w.username IS NULL OR w.username = ''), w.run_hash) END
    AS seat_rank,
  row_number() OVER (PARTITION BY w.run_key, w.character
    ORDER BY (w.username IS NULL OR w.username = ''), w.run_hash) AS char_rank
FROM wins w LEFT JOIN parties p USING (run_key)
ORDER BY w.run_time, w.run_hash
"""

_BOARD_COLS = (
    "run_hash, character, ascension, game_mode, run_time, floors_reached,"
    " deck_size, relic_count, username, submitted_at, build_id, was_abandoned,"
    " player_count"
)


def build_leaderboard_table() -> int:
    """Every winning run the ladders can show, as leaderboard.parquet: one
    row per stored run document with the submitter's overall win rate, a
    run_key shared by the seats of one co-op run, and that run's party.
    Every filter the leaderboard page can send is a slice of this table."""
    from .runs_db_mongo import WINRATE_MIN_RUNS

    con = _connect(build=True)
    tmp = LAKE_DIR / (_LEADERBOARD_NAME + ".tmp")
    try:
        con.execute(
            "COPY ("
            + _LEADERBOARD_SQL.format(
                lake=LAKE_DIR,
                official=official_characters_sql(),
                unlisted=_unlisted_runs_sql(LAKE_DIR),
                min_runs=int(WINRATE_MIN_RUNS),
            )
            + f") TO '{tmp}' (FORMAT parquet, COMPRESSION zstd,"
            " ROW_GROUP_SIZE 20000)"
        )
        n = con.execute(f"SELECT count(*) FROM read_parquet('{tmp}')").fetchone()[0]
    finally:
        con.close()
    tmp.replace(LAKE_DIR / _LEADERBOARD_NAME)
    logger.info("leaderboard table stored: %d rows", n)
    return int(n)


def _sql_strings(values) -> str:
    """Quoted SQL string literals. Binding costs a failed pandas import per
    parameter, which adds up over a thousand run hashes."""
    return ", ".join("'" + str(v).replace("'", "''") + "'" for v in values)


def _board_where(
    character: str | None,
    players: str | None,
    game_mode: str | None,
    ascension_min: int | None = None,
    winrate_min: float | None = None,
    build_id: str | None = None,
) -> tuple[str, list]:
    from .runs_db_mongo import OFFICIAL_CHARACTERS

    where: list[str] = []
    args: list = []
    if character:
        where.append("character = ?")
        args.append(character.upper())
    else:
        official = sorted(OFFICIAL_CHARACTERS)
        where.append(f"character IN ({', '.join('?' for _ in official)})")
        args.extend(official)
    if players in ("single", "1"):
        where.append("player_count = 1")
    elif players in ("2", "3"):
        where.append("player_count = ?")
        args.append(int(players))
    elif players == "4":
        where.append("player_count >= 4")
    elif players == "multi":
        where.append("player_count > 1")
    if game_mode:
        where.append("game_mode = ?")
        args.append(game_mode)
    if ascension_min is not None:
        where.append("ascension >= ?")
        args.append(max(int(ascension_min), 0))
    if winrate_min is not None:
        where.append("user_wr >= ?")
        args.append(float(winrate_min))
    if build_id:
        where.append("build_id = ?")
        args.append(build_id)
    return " AND ".join(where), args


def _board_page(
    con,
    src: str,
    category: str,
    filters: dict,
    limit: int,
    offset: int = 0,
    exclude: list[str] | None = None,
) -> tuple[list[dict], int]:
    """One page of a board plus its exact size. A co-op run is one row: the
    first matching seat (named seats first) stands for the run."""
    where, args = _board_where(**filters)
    order = (
        "ascension DESC, run_time ASC, run_hash ASC"
        if category == "highest_ascension"
        else "run_time ASC, run_hash ASC"
    )
    if exclude:
        where += (
            f" AND run_key NOT IN (SELECT run_key FROM {src}"
            f" WHERE run_hash IN ({_sql_strings(exclude)}))"
        )
    if filters.get("winrate_min") is not None:
        picked = (
            f"SELECT * EXCLUDE (party) FROM {src} WHERE {where}"
            " QUALIFY row_number() OVER (PARTITION BY run_key ORDER BY"
            " (username IS NULL OR username = ''), run_hash) = 1"
        )
    else:
        rank = "char_rank" if filters.get("character") else "seat_rank"
        picked = f"SELECT * EXCLUDE (party) FROM {src} WHERE {where} AND {rank} = 1"
    total = con.execute(f"SELECT count(*) FROM ({picked})", args).fetchone()[0]
    rows = con.execute(
        f"SELECT {_BOARD_COLS} FROM ({picked}) ORDER BY {order}"
        f" LIMIT {int(limit)} OFFSET {int(offset)}",
        args,
    ).fetchall()
    parties: dict[str, list] = {}
    coop = [r for r in rows if (r[12] or 1) > 1]
    if coop:
        times = [r[4] for r in coop if r[4] is not None]
        span = (
            f" AND run_time BETWEEN {int(min(times))} AND {int(max(times))}"
            if len(times) == len(coop)
            else ""
        )
        parties = dict(
            con.execute(
                f"SELECT run_hash, party FROM {src} WHERE run_hash IN"
                f" ({_sql_strings(r[0] for r in coop)}){span}"
            ).fetchall()
        )
    runs = []
    for r in rows:
        row = {
            "run_hash": r[0],
            "character": r[1],
            "win": 1,
            "was_abandoned": int(bool(r[11])),
            "ascension": r[2],
            "game_mode": r[3],
            "run_time": r[4],
            "floors_reached": r[5],
            "deck_size": r[6],
            "relic_count": r[7],
            "username": r[8],
            "submitted_at": r[9].isoformat() if r[9] is not None else None,
            "build_id": r[10],
            "player_count": r[12],
        }
        if parties.get(r[0]):
            row["party"] = [
                {
                    "run_hash": m["run_hash"],
                    "character": m["character"],
                    "username": m["username"],
                }
                for m in parties[r[0]]
            ]
        runs.append(row)
    return runs, int(total)


def _board_doc(runs: list[dict], total: int, category: str, page: int, per: int):
    return {
        "runs": runs,
        "total": total,
        "page": page,
        "per_page": per,
        "total_pages": (total + per - 1) // per,
        "total_is_lower_bound": False,
        "category": category,
    }


def leaderboard_slice(
    category: str = "fastest",
    character: str | None = None,
    players: str | None = None,
    game_mode: str | None = None,
    page: int = 1,
    limit: int = 50,
    ascension_min: int | None = None,
    winrate_min: float | None = None,
    build_id: str | None = None,
    exclude: list[str] | None = None,
) -> dict | None:
    """Any leaderboard page as a slice of the stored table. None when the
    table is not there, so the caller can fall back."""
    path = LAKE_DIR / _LEADERBOARD_NAME
    if not path.exists():
        return None
    filters = {
        "character": character,
        "players": players,
        "game_mode": game_mode,
        "ascension_min": ascension_min,
        "winrate_min": winrate_min,
        "build_id": build_id,
    }
    per_page = max(1, min(int(limit), 100))
    page = max(int(page), 1)
    con = _connect()
    try:
        runs, total = _board_page(
            con,
            f"read_parquet('{path}')",
            category,
            filters,
            per_page,
            (page - 1) * per_page,
            exclude,
        )
    finally:
        con.close()
    return _board_doc(runs, total, category, page, per_page)


def leaderboard_table_time():
    """When the stored leaderboard table was written (UTC), None without one."""
    from datetime import datetime, timezone

    try:
        mtime = (LAKE_DIR / _LEADERBOARD_NAME).stat().st_mtime
    except OSError:
        return None
    return datetime.fromtimestamp(mtime, tz=timezone.utc)


def leaderboard_rank(run_hash: str, category: str = "fastest") -> int | None:
    """Where a run stands on its own board (character, party size, game
    mode), counting each co-op run once. None when the stored table does
    not hold the run."""
    path = LAKE_DIR / _LEADERBOARD_NAME
    if not path.exists():
        return None
    src = f"read_parquet('{path}')"
    con = _connect()
    try:
        row = con.execute(
            "SELECT character, player_count, game_mode, ascension, run_time,"
            f" run_key FROM {src} WHERE run_hash = ?",
            [run_hash],
        ).fetchone()
        if row is None:
            return None
        character, size, mode, asc, run_time, run_key = row
        where = "character = ? AND game_mode = ? AND char_rank = 1 AND run_key <> ?"
        args: list = [character, mode, run_key]
        if size >= 4:
            where += " AND player_count >= 4"
        else:
            where += " AND player_count = ?"
            args.append(size)
        if category == "highest_ascension":
            where += " AND (ascension > ? OR (ascension = ? AND run_time < ?))"
            args.extend([asc, asc, run_time])
        else:
            where += " AND run_time < ?"
            args.append(run_time)
        ahead = con.execute(
            f"SELECT count(*) FROM {src} WHERE {where}", args
        ).fetchone()[0]
    finally:
        con.close()
    return int(ahead) + 1


def leaderboard_boards(build: bool = True) -> dict[str, dict] | None:
    """Every HOT leaderboard combo cut from the leaderboard table (the Mongo
    aggregation took ~10 minutes per cycle; this takes seconds). build=True
    rebuilds the table from the lake first, which only the ingest can do;
    the serving refresher re-cuts from the stored table. Totals are exact.
    None when there is nothing to cut from."""
    from .runs_db_mongo import (
        HOT_LEADERBOARD_COMBOS,
        LEADERBOARD_BOARD_ROWS,
        _leaderboard_key,
    )

    path = LAKE_DIR / _LEADERBOARD_NAME
    if build:
        if not available("run_scalars.parquet", "excluded.parquet"):
            return None
        build_leaderboard_table()
    elif not path.exists():
        return None
    con = _connect(build=build)
    try:
        src = f"read_parquet('{path}')"
        if build:
            con.execute(f"CREATE OR REPLACE TEMP TABLE lb AS SELECT * FROM {src}")
            src = "lb"
        out: dict[str, dict] = {}
        for combo in HOT_LEADERBOARD_COMBOS:
            cat = combo.get("category", "fastest")
            ch, pl, gm = (
                combo.get("character"),
                combo.get("players"),
                combo.get("game_mode"),
            )
            runs, total = _board_page(
                con,
                src,
                cat,
                {"character": ch, "players": pl, "game_mode": gm},
                LEADERBOARD_BOARD_ROWS,
            )
            out[
                _leaderboard_key(category=cat, character=ch, players=pl, game_mode=gm)
            ] = _board_doc(runs, total, cat, 1, 50)
        return out
    finally:
        con.close()


def deep_tables_by_key() -> dict[str, dict]:
    """{summary-doc key: tables} from the stored artifact; {} when absent."""
    import json as _json

    from .runs_db_mongo import _filter_key

    try:
        doc = _json.loads((LAKE_DIR / _DEEP_TABLES_NAME).read_text())
    except Exception:
        return {}
    return {
        _filter_key(**c.get("filters", {})): c.get("tables", {})
        for c in doc.get("combos", [])
    }


_warmer_started = False


def start_artifact_warmer(interval: int = 60) -> None:
    """Per-worker daemon that re-reads every serving artifact on a timer,
    so the multi-MB gunzip+parse after a pull happens here instead of in
    the first visitor's request. Accessors are mtime-cached: an unchanged
    artifact costs one stat() per tick, and the hot folds only recompute
    when the cube's mtime moved."""
    global _warmer_started
    if _warmer_started:
        return
    _warmer_started = True
    import threading
    import time

    warmed: dict = {}

    def _tick() -> None:
        try:
            hit = _compact_entity_cube()
            if hit is not None and warmed.get("cube") != hit[0]:
                players = ("solo", "2p", "3p", "4p")
                skills = ("a10", "wr30", "wr50", "wr75")
                versions = cube_versions()
                keys = [
                    "all",
                    *skills,
                    *players,
                    *(f"{p}:{s}" for p in players for s in skills),
                    *versions,
                    *(f"a10:{v}" for v in versions),
                ]
                for etype in ("cards", "relics", "potions"):
                    for bk in keys:
                        entity_bracket_fold(etype, bk)
                        entity_character_fold(etype, bk)
                warmed["cube"] = hit[0]
        except Exception:
            pass
        for load in (
            lambda: community_payload(None),
            lambda: community_payload("a10"),
            entity_store_with_mtime,
            encounter_store_with_mtime,
            deep_tables_by_key,
        ):
            try:
                load()
            except Exception:
                pass
        try:
            from . import charts_blob_lake

            charts_blob_lake.charts_blob_with_mtime()
        except Exception:
            pass
        try:
            from . import metrics_cache

            metrics_cache.maybe_prewarm()
        except Exception:
            pass

    def _loop() -> None:
        while True:
            _tick()
            time.sleep(interval)

    threading.Thread(target=_loop, daemon=True, name="lake-warmer").start()
