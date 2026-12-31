"""PostgreSQL access layer for the Garmin dashboard cache.

When DATABASE_URL is set, the dashboard reads pre-synced data from PostgreSQL
instead of calling Garmin live. The schema is auto-created on first connect.
"""
import atexit
import logging
import os
import threading
from contextlib import contextmanager
from datetime import date

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

logger = logging.getLogger(__name__)

DATABASE_URL = os.environ.get("DATABASE_URL")


def _database_url() -> str | None:
    return os.environ.get("DATABASE_URL") or DATABASE_URL


def _date_prefix(value) -> str | None:
    if not value:
        return None
    text = str(value)
    return text[:10] if len(text) >= 10 else None


def _km_to_meters(value) -> int | None:
    if value is None:
        return None
    return round(float(value) * 1000)


def _meters_to_km(value) -> float | None:
    if value is None:
        return None
    return round(float(value) / 1000, 3)


def is_configured() -> bool:
    return bool(_database_url())


# A single dashboard page load makes 6-9 separate queries (today's metrics,
# trends, recent activities, weekly summaries, records, profile, goals, sync
# state). Each used to open — and TLS-handshake, and authenticate — a brand
# new connection, which on a remote, low-tier instance (e.g. an Azure B1
# burstable Postgres) can easily cost more than the query itself; that
# per-query handshake, not query execution, was the dominant cost of a page
# load. A small pool keeps a handful of connections warm and reuses them
# instead. Created lazily (not at import time) so importing this module
# without DATABASE_URL set — e.g. in tests — stays a no-op.
_pool: ConnectionPool | None = None
_pool_lock = threading.Lock()


def _get_pool() -> ConnectionPool:
    global _pool
    database_url = _database_url()
    if not database_url:
        raise RuntimeError("DATABASE_URL is not set; PostgreSQL sync requires a database connection string.")
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                _pool = ConnectionPool(database_url, min_size=3, max_size=8, open=True)
                atexit.register(close_pool)
    return _pool


def close_pool():
    """Close the pool's connections and worker threads. Runs at exit: left
    to the pool's own finaliser, the threads are joined during interpreter
    shutdown, which Python 3.14 refuses (PythonFinalizationError)."""
    global _pool
    pool, _pool = _pool, None
    if pool is not None:
        pool.close()


@contextmanager
def get_conn():
    with _get_pool().connection() as conn:
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


# Training plans (Claude Coach). Each plan is stored as its whole JSON
# document, keyed by meta.id; at most one is active, others are future (planned
# ahead, still editable) or archived (read-only).
# Every change writes a full snapshot to training_plan_revisions so any edit
# can be undone. Completion and Garmin links live in their own table, keyed by
# workout id, so replacing or restoring the plan content never loses them.
TRAINING_PLAN_SCHEMA = """
    CREATE TABLE IF NOT EXISTS training_plans (
        id           TEXT PRIMARY KEY,
        status       TEXT NOT NULL DEFAULT 'active'
                     CHECK (status IN ('active', 'future', 'archived')),
        plan         JSONB NOT NULL,
        version      INTEGER NOT NULL DEFAULT 1,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
        archived_at  TIMESTAMPTZ
    );
    -- Tables created before future plans existed only allow active/archived.
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE conrelid = 'training_plans'::regclass AND contype = 'c'
              AND pg_get_constraintdef(oid) LIKE '%future%'
        ) THEN
            ALTER TABLE training_plans DROP CONSTRAINT IF EXISTS training_plans_status_check;
            ALTER TABLE training_plans ADD CONSTRAINT training_plans_status_check
                CHECK (status IN ('active', 'future', 'archived'));
        END IF;
    END $$;
    CREATE UNIQUE INDEX IF NOT EXISTS idx_training_plans_one_active
        ON training_plans ((true)) WHERE status = 'active';

    CREATE TABLE IF NOT EXISTS training_plan_revisions (
        plan_id     TEXT NOT NULL REFERENCES training_plans(id) ON DELETE CASCADE,
        version     INTEGER NOT NULL,
        plan        JSONB NOT NULL,
        source      TEXT NOT NULL,
        summary     TEXT,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (plan_id, version)
    );

    CREATE TABLE IF NOT EXISTS training_plan_workout_state (
        plan_id                TEXT NOT NULL REFERENCES training_plans(id) ON DELETE CASCADE,
        workout_id             TEXT NOT NULL,
        completed              BOOLEAN NOT NULL DEFAULT FALSE,
        completed_at           TIMESTAMPTZ,
        activity_id            BIGINT,
        notes                  TEXT,
        garmin_workout_id      BIGINT,
        garmin_scheduled_date  DATE,
        skipped                BOOLEAN,
        skipped_at             TIMESTAMPTZ,
        skipped_auto           BOOLEAN NOT NULL DEFAULT FALSE,
        skip_reason            TEXT,
        updated_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (plan_id, workout_id)
    );
    -- Skipping came later. skipped is NULL until decided: TRUE once skipped
    -- (by hand, or automatically once its day passed), FALSE when un-skipped
    -- by hand — so the automatic skip never overrides the athlete.
    ALTER TABLE training_plan_workout_state ADD COLUMN IF NOT EXISTS skipped BOOLEAN;
    ALTER TABLE training_plan_workout_state ADD COLUMN IF NOT EXISTS skipped_at TIMESTAMPTZ;
    ALTER TABLE training_plan_workout_state ADD COLUMN IF NOT EXISTS skipped_auto BOOLEAN NOT NULL DEFAULT FALSE;
    ALTER TABLE training_plan_workout_state ADD COLUMN IF NOT EXISTS skip_reason TEXT;

    -- create_training_plan's idempotency keys: a retried call with the same key
    -- and payload gets the first call's result instead of a second plan.
    CREATE TABLE IF NOT EXISTS training_plan_idempotency (
        key           TEXT PRIMARY KEY,
        plan_id       TEXT NOT NULL REFERENCES training_plans(id) ON DELETE CASCADE,
        request_hash  TEXT NOT NULL,
        result        JSONB NOT NULL,
        created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
    );
"""

# The published calendar feed (tools/plan_calendar.py): one row holding the
# weekly start-time schedule and the read-only feed token. It lives beside the
# plans rather than in them, so the schedule carries over to the next plan.
CALENDAR_SCHEMA = """
    CREATE TABLE IF NOT EXISTS calendar_settings (
        id                INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
        default_time      TEXT NOT NULL DEFAULT '06:00',
        slots             JSONB NOT NULL DEFAULT '[]'::jsonb,
        feed_token        TEXT,
        token_created_at  TIMESTAMPTZ,
        updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
    );
"""


# Seasons (tools/season_service.py): a season owns races, goals and objectives
# and groups plans. Goals, objectives and the plan -> goal race choices are
# small JSON lists on the season row; races get a table of their own. A plan's
# season is a column beside its JSON (training_plans.season_id), so replacing or
# restoring a plan never unlinks it and the plan schema is untouched.
SEASON_SCHEMA = """
    CREATE TABLE IF NOT EXISTS seasons (
        id               TEXT PRIMARY KEY,
        name             TEXT NOT NULL,
        start_date       DATE NOT NULL,
        end_date         DATE NOT NULL,
        status           TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
        goals            JSONB NOT NULL DEFAULT '[]'::jsonb,
        objectives       JSONB NOT NULL DEFAULT '[]'::jsonb,
        plan_goal_races  JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
    );

    CREATE TABLE IF NOT EXISTS season_races (
        id          TEXT PRIMARY KEY,
        season_id   TEXT NOT NULL REFERENCES seasons(id) ON DELETE CASCADE,
        name        TEXT NOT NULL,
        race_date   DATE NOT NULL,
        priority    TEXT NOT NULL CHECK (priority IN ('A', 'B', 'C')),
        race_type   TEXT NOT NULL DEFAULT 'other',
        goal        TEXT NOT NULL DEFAULT '',
        location    TEXT NOT NULL DEFAULT '',
        url         TEXT NOT NULL DEFAULT '',
        notes       TEXT NOT NULL DEFAULT '',
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    CREATE INDEX IF NOT EXISTS idx_season_races_season ON season_races (season_id, race_date);

    ALTER TABLE training_plans ADD COLUMN IF NOT EXISTS season_id TEXT;
"""


# The redesigned Activity / Trends / Fitness tabs. Garmin only exposes the
# current thresholds, race predictions and records, so the sync job keeps a
# daily copy of each to chart how they move. Metric values are stored in one
# unit per metric: watts, bpm, seconds per km (threshold pace), seconds per
# 100 m (CSS), ml/kg/min (VO2max).
DASHBOARD_HISTORY_SCHEMA = """
    CREATE TABLE IF NOT EXISTS threshold_snapshots (
        snapshot_date  DATE NOT NULL,
        source         TEXT NOT NULL CHECK (source IN ('garmin', 'plan')),
        metric         TEXT NOT NULL,
        value          REAL NOT NULL,
        synced_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (snapshot_date, source, metric)
    );

    CREATE TABLE IF NOT EXISTS race_prediction_snapshots (
        snapshot_date  DATE NOT NULL,
        distance       TEXT NOT NULL,
        seconds        INTEGER NOT NULL,
        synced_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (snapshot_date, distance)
    );

    -- One row each time a personal record changes, with the value it beat.
    CREATE TABLE IF NOT EXISTS personal_record_history (
        id                     SERIAL PRIMARY KEY,
        sport                  TEXT NOT NULL,
        record_type            TEXT NOT NULL,
        value_raw              REAL,
        value_formatted        TEXT,
        record_date            DATE,
        activity_id            BIGINT,
        previous_value_raw     REAL,
        previous_formatted     TEXT,
        previous_record_date   DATE,
        detected_at            TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    CREATE INDEX IF NOT EXISTS idx_personal_record_history_date
        ON personal_record_history (record_date DESC);

    -- Best efforts inside each activity (fastest 5K within a run, best
    -- 20 minutes of a ride, ...), keyed like personal_records, so recent
    -- efforts close to a record can be found. value: seconds, or watts.
    CREATE TABLE IF NOT EXISTS activity_best_efforts (
        garmin_id      BIGINT NOT NULL,
        sport          TEXT NOT NULL,
        record_type    TEXT NOT NULL,
        value          REAL NOT NULL,
        activity_date  DATE,
        PRIMARY KEY (garmin_id, record_type)
    );
    CREATE INDEX IF NOT EXISTS idx_activity_best_efforts_type
        ON activity_best_efforts (sport, record_type, activity_date DESC);

    -- Manual corrections to automatic per-activity flags (commute detection).
    CREATE TABLE IF NOT EXISTS activity_overrides (
        garmin_id   BIGINT PRIMARY KEY,
        is_commute  BOOLEAN,
        updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    );

    -- App-wide settings as one JSON value per key (e.g. 'goal_race').
    CREATE TABLE IF NOT EXISTS app_settings (
        key         TEXT PRIMARY KEY,
        value       JSONB NOT NULL,
        updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    );

    INSERT INTO sync_state (data_type) VALUES
        ('threshold_snapshots'), ('race_predictions')
    ON CONFLICT DO NOTHING;
"""


# Pending activity reviews (tools/activity_reviews.py): when a sync brings in a
# new activity that matches a planned workout (same date and sport, not yet
# completed or linked), a row is queued here so the assistant can review the
# session. One row per (workout, activity) pair, ever — re-syncing never
# queues it twice. Plan data is only read to find the match.
PENDING_REVIEWS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS pending_activity_reviews (
        id               SERIAL PRIMARY KEY,
        plan_id          TEXT NOT NULL,
        workout_id       TEXT NOT NULL,
        activity_id      BIGINT NOT NULL,
        review_date      DATE NOT NULL,
        created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
        acknowledged_at  TIMESTAMPTZ,
        UNIQUE (workout_id, activity_id)
    );
    CREATE INDEX IF NOT EXISTS idx_pending_activity_reviews_open
        ON pending_activity_reviews (review_date) WHERE acknowledged_at IS NULL;
"""


def ensure_schema():
    """Create tables if they don't exist. Safe to call on every startup."""
    if not is_configured():
        return
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS daily_metrics (
                    metric_date      DATE PRIMARY KEY,
                    resting_hr       SMALLINT,
                    hrv              SMALLINT,
                    sleep_score      SMALLINT,
                    stress           SMALLINT,
                    steps            INTEGER,
                    training_load    REAL,
                    body_battery_wake  SMALLINT,
                    body_battery_drain SMALLINT,
                    sleep_data       JSONB,
                    health_data      JSONB,
                    readiness_data   JSONB,
                    training_data    JSONB,
                    training_status_data JSONB,
                    synced_at        TIMESTAMPTZ NOT NULL DEFAULT now()
                );

                CREATE TABLE IF NOT EXISTS activities (
                    garmin_id        BIGINT PRIMARY KEY,
                    activity_date    TIMESTAMPTZ NOT NULL,
                    activity_type    TEXT NOT NULL,
                    name             TEXT,
                    distance_km      REAL,
                    duration_min     REAL,
                    avg_hr           SMALLINT,
                    training_load    REAL,
                    summary          JSONB,
                    synced_at        TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE INDEX IF NOT EXISTS idx_activities_date
                    ON activities (activity_date DESC);

                CREATE TABLE IF NOT EXISTS activity_details (
                    garmin_id   BIGINT PRIMARY KEY,
                    detail      JSONB,
                    route       JSONB,
                    synced_at   TIMESTAMPTZ NOT NULL DEFAULT now()
                );

                CREATE TABLE IF NOT EXISTS personal_records (
                    sport           TEXT NOT NULL,
                    record_type     TEXT NOT NULL,
                    value_raw       REAL,
                    value_formatted TEXT,
                    record_date     DATE,
                    activity_id     BIGINT,
                    synced_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY (sport, record_type)
                );

                CREATE TABLE IF NOT EXISTS athlete_profile (
                    id           INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
                    profile_data JSONB,
                    synced_at    TIMESTAMPTZ NOT NULL DEFAULT now()
                );

                CREATE TABLE IF NOT EXISTS active_goals (
                    id         SERIAL PRIMARY KEY,
                    goals_data JSONB,
                    synced_at  TIMESTAMPTZ NOT NULL DEFAULT now()
                );

                CREATE TABLE IF NOT EXISTS gear (
                    id              TEXT PRIMARY KEY,
                    name            TEXT NOT NULL,
                    type            TEXT,
                    status          TEXT,
                    usage_meters    BIGINT,
                    lifespan_meters BIGINT,
                    created_date    DATE,
                    retired_date    DATE,
                    source          TEXT NOT NULL DEFAULT 'garmin',
                    raw_data        JSONB,
                    last_synced     TIMESTAMPTZ NOT NULL DEFAULT now(),
                    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
                    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
                );

                CREATE TABLE IF NOT EXISTS bike_components (
                    id                      TEXT PRIMARY KEY,
                    gear_id                 TEXT NOT NULL REFERENCES gear(id) ON DELETE CASCADE,
                    parent_gear_id          TEXT REFERENCES gear(id) ON DELETE SET NULL,
                    component_type          TEXT NOT NULL,
                    service_interval_meters BIGINT,
                    notify                  BOOLEAN NOT NULL DEFAULT TRUE,
                    install_date            DATE NOT NULL,
                    install_usage_meters    BIGINT NOT NULL DEFAULT 0,
                    notes                   TEXT,
                    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
                    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_bike_components_parent_gear
                    ON bike_components (parent_gear_id, gear_id);

                CREATE TABLE IF NOT EXISTS bike_component_services (
                    id                  TEXT PRIMARY KEY,
                    bike_component_id   TEXT NOT NULL REFERENCES bike_components(id) ON DELETE CASCADE,
                    service_type        TEXT NOT NULL,
                    service_interval_meters BIGINT,
                    notify              BOOLEAN NOT NULL DEFAULT TRUE,
                    notes               TEXT,
                    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
                    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_bike_component_services_type
                    ON bike_component_services (bike_component_id, lower(service_type));

                CREATE TABLE IF NOT EXISTS bike_component_service_logs (
                    id                         TEXT PRIMARY KEY,
                    bike_component_service_id  TEXT NOT NULL REFERENCES bike_component_services(id) ON DELETE CASCADE,
                    service_date               DATE NOT NULL,
                    service_datetime           TIMESTAMPTZ,
                    service_type               TEXT NOT NULL,
                    usage_meters               BIGINT NOT NULL,
                    notes                      TEXT,
                    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE INDEX IF NOT EXISTS idx_bike_component_service_logs_date
                    ON bike_component_service_logs (service_date DESC, created_at DESC);

                CREATE TABLE IF NOT EXISTS sync_state (
                    data_type         TEXT PRIMARY KEY,
                    last_synced_date  DATE,
                    last_sync_time    TIMESTAMPTZ,
                    status            TEXT DEFAULT 'ok',
                    error_message     TEXT
                );

                INSERT INTO sync_state (data_type) VALUES
                    ('daily_metrics'), ('activities'), ('activity_details'),
                    ('personal_records'), ('athlete_profile'), ('active_goals'),
                    ('gear')
                ON CONFLICT DO NOTHING;
            """)
            cur.execute(TRAINING_PLAN_SCHEMA)
            cur.execute(CALENDAR_SCHEMA)
            cur.execute(SEASON_SCHEMA)
            cur.execute(DASHBOARD_HISTORY_SCHEMA)
            cur.execute(SYNC_RUNS_SCHEMA)
            cur.execute(PENDING_REVIEWS_SCHEMA)
    logger.info("Database schema verified")


# ── READ OPERATIONS (used by the dashboard) ──────────────────────────────────

def get_today_metrics(date_str: str) -> dict | None:
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT * FROM daily_metrics WHERE metric_date = %s", (date_str,)
            )
            return cur.fetchone()


def get_trend_metrics(start_date: str, end_date: str) -> list[dict]:
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT metric_date, resting_hr, hrv, sleep_score, stress,
                          steps, training_load, body_battery_wake, body_battery_drain,
                          training_status_data
                   FROM daily_metrics
                   WHERE metric_date BETWEEN %s AND %s
                   ORDER BY metric_date""",
                (start_date, end_date),
            )
            return cur.fetchall()


def get_recovery_days(start_date: str, end_date: str) -> list[dict]:
    """The stored sleep / readiness / health / training-readiness payloads
    for each synced day in range, oldest first — the Recovery page's data."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT metric_date, sleep_data, readiness_data, health_data, training_data
                   FROM daily_metrics
                   WHERE metric_date BETWEEN %s AND %s
                   ORDER BY metric_date""",
                (start_date, end_date),
            )
            return cur.fetchall()


def get_training_status_days(start_date: str, end_date: str) -> list[dict]:
    """The stored readiness / training-readiness / training-status payloads
    for each synced day in range, oldest first — the Training Status page's
    data (acute-load history, HRV history, the day's status)."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT metric_date, readiness_data, training_data, training_status_data
                   FROM daily_metrics
                   WHERE metric_date BETWEEN %s AND %s
                   ORDER BY metric_date""",
                (start_date, end_date),
            )
            return cur.fetchall()


def get_readiness_scores(start_date: str, end_date: str) -> dict[str, int]:
    """Training readiness score per synced day in range ({iso date: score}),
    for the Recovery page's calendar dots."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT metric_date,
                          NULLIF(training_data -> 'readiness' ->> 'score', '')::numeric AS score
                   FROM daily_metrics
                   WHERE metric_date BETWEEN %s AND %s""",
                (start_date, end_date),
            )
            return {str(r["metric_date"]): int(r["score"]) for r in cur.fetchall()
                    if r.get("score") is not None}


def get_trend_series_rows(start_date: str, end_date: str) -> list[dict]:
    """Per-day trend values for the get_trends MCP tool, one row per synced
    day. HRV and body battery come out of the stored tool payloads rather than
    the scalar columns, since those JSON fields are what the live get_trends
    reads (the hrv column holds sleep's avgOvernightHrv, and the
    body_battery_* columns aren't populated by the sync job)."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT metric_date, resting_hr, sleep_score, stress, steps,
                          training_load,
                          COALESCE((readiness_data -> 'hrv' ->> 'last_night_avg')::numeric,
                                   hrv) AS hrv,
                          COALESCE((readiness_data -> 'body_battery' ->> 'highest')::numeric,
                                   body_battery_wake) AS body_battery_wake,
                          COALESCE((readiness_data -> 'body_battery' ->> 'drained')::numeric,
                                   body_battery_drain) AS body_battery_drain,
                          synced_at
                   FROM daily_metrics
                   WHERE metric_date BETWEEN %s AND %s
                   ORDER BY metric_date""",
                (start_date, end_date),
            )
            return cur.fetchall()


def get_recent_activities(limit: int = 20) -> list[dict]:
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT garmin_id, activity_date, activity_type, name,
                          distance_km, duration_min, avg_hr, training_load, summary
                   FROM activities ORDER BY activity_date DESC LIMIT %s""",
                (limit,),
            )
            return cur.fetchall()


def get_weekly_activities(week_start: str, week_end: str) -> list[dict]:
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT summary FROM activities
                   WHERE activity_date >= %s AND activity_date < %s
                   ORDER BY activity_date DESC""",
                (week_start, week_end),
            )
            return cur.fetchall()


def get_personal_records_from_db() -> dict:
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT * FROM personal_records ORDER BY sport, record_type")
            rows = cur.fetchall()
    result: dict[str, list] = {}
    for row in rows:
        sport = row["sport"]
        result.setdefault(sport, []).append({
            "label": row["record_type"],
            "value_raw": row["value_raw"],
            "value_formatted": row["value_formatted"],
            "date": str(row["record_date"]) if row["record_date"] else None,
            "activity_id": row["activity_id"],
        })
    return result


def get_athlete_profile_from_db() -> dict | None:
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT profile_data FROM athlete_profile WHERE id = 1")
            row = cur.fetchone()
            return row["profile_data"] if row else None


def get_active_goals_from_db() -> list | None:
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT goals_data FROM active_goals ORDER BY synced_at DESC LIMIT 1"
            )
            row = cur.fetchone()
            return row["goals_data"] if row else None


def get_activity_detail_from_db(garmin_id: int) -> dict | None:
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT detail, route FROM activity_details WHERE garmin_id = %s",
                (garmin_id,),
            )
            return cur.fetchone()


_ACTIVITY_BRIEF_COLUMNS = """garmin_id, activity_date, activity_type, name,
                              distance_km, duration_min, summary"""


def get_activities_in_range(start_date: str, end_date: str) -> list[dict]:
    """Synced activities from start_date up to (not including) end_date,
    oldest first — for matching them to a training plan's workouts."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"""SELECT {_ACTIVITY_BRIEF_COLUMNS} FROM activities
                    WHERE activity_date >= %s AND activity_date < %s
                    ORDER BY activity_date""",
                (start_date, end_date),
            )
            return cur.fetchall()


def get_activities_by_ids(garmin_ids: list[int]) -> dict[int, dict]:
    """{garmin_id: row} for the synced activities among ``garmin_ids``."""
    if not garmin_ids:
        return {}
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"SELECT {_ACTIVITY_BRIEF_COLUMNS} FROM activities WHERE garmin_id = ANY(%s)",
                (list(garmin_ids),),
            )
            return {row["garmin_id"]: row for row in cur.fetchall()}


def get_activity_with_detail(garmin_id: int) -> dict | None:
    """The activity-detail page's full payload: the `activities` row's own
    columns (name, date, distance, duration, avg HR, training load, sport
    type) plus the matching `activity_details` row's `detail`/`route` JSONB.

    None when the activity hasn't been synced yet, or its detail row hasn't
    been populated yet (sync_garmin.py backfills `activity_details`
    separately from `activities`, so there's a lag after a brand new
    activity first appears).
    """
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT a.garmin_id, a.activity_date, a.activity_type, a.name,
                          a.distance_km, a.duration_min, a.avg_hr, a.training_load,
                          a.summary ->> 'date' AS local_start_iso,
                          d.detail, d.route
                   FROM activities a
                   JOIN activity_details d ON d.garmin_id = a.garmin_id
                   WHERE a.garmin_id = %s""",
                (garmin_id,),
            )
            return cur.fetchone()


def get_sync_state() -> dict:
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT * FROM sync_state")
            return {row["data_type"]: dict(row) for row in cur.fetchall()}


def get_gear_items_from_db() -> list[dict]:
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT id, name, type, status, usage_meters, lifespan_meters,
                          created_date, retired_date, source, raw_data
                   FROM gear
                   ORDER BY lower(name)"""
            )
            rows = cur.fetchall()

    items = []
    for row in rows:
        raw = dict(row["raw_data"] or {})
        raw.update({
            "uuid": row["id"],
            "name": row["name"],
            "activity_type": row["type"],
            "status": row["status"],
            "distance_km": _meters_to_km(row["usage_meters"]),
            "max_distance_km": _meters_to_km(row["lifespan_meters"]),
            "date_begin": row["created_date"].isoformat() if row["created_date"] else None,
            "date_end": row["retired_date"].isoformat() if row["retired_date"] else None,
            "source": row["source"],
        })
        items.append(raw)
    return items


def read_gear_tracker_data() -> dict:
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT bc.*, component.name AS component_name,
                          component.source AS component_source,
                          parent.name AS parent_gear_name
                   FROM bike_components bc
                   JOIN gear component ON component.id = bc.gear_id
                   LEFT JOIN gear parent ON parent.id = bc.parent_gear_id
                   ORDER BY lower(coalesce(parent.name, '')), lower(component.name)"""
            )
            components = [
                {
                    "id": row["id"],
                    "bike_uuid": row["parent_gear_id"],
                    "bike_name": row["parent_gear_name"],
                    "name": row["component_name"],
                    "component_type": row["component_type"],
                    "install_date": row["install_date"].isoformat(),
                    "install_distance_km": _meters_to_km(row["install_usage_meters"]),
                    "maintenance_interval_km": _meters_to_km(row["service_interval_meters"]),
                    "linked_gear_uuid": row["gear_id"] if row["gear_id"] != row["id"] else None,
                    "notify": row["notify"],
                }
                for row in cur.fetchall()
            ]

            cur.execute(
                """SELECT *
                   FROM bike_component_services
                   ORDER BY lower(service_type)"""
            )
            component_services = [
                {
                    "id": row["id"],
                    "component_id": row["bike_component_id"],
                    "service_type": row["service_type"],
                    "service_interval_km": _meters_to_km(row["service_interval_meters"]),
                    "notify": row["notify"],
                    "notes": row["notes"],
                }
                for row in cur.fetchall()
            ]

            cur.execute(
                """SELECT bcsl.*
                   FROM bike_component_service_logs bcsl
                   JOIN bike_component_services bcs ON bcs.id = bcsl.bike_component_service_id
                   JOIN bike_components bc ON bc.id = bcs.bike_component_id
                   ORDER BY bcsl.service_date DESC, bcsl.created_at DESC
                   LIMIT 1000"""
            )
            maintenance_log = [
                {
                    "id": row["id"],
                    "service_id": row["bike_component_service_id"],
                    "date": row["service_date"].isoformat(),
                    "service_datetime": row["service_datetime"].isoformat() if row["service_datetime"] else None,
                    "action": row["service_type"],
                    "distance_at_service_km": _meters_to_km(row["usage_meters"]),
                    "notes": row["notes"],
                }
                for row in cur.fetchall()
            ]

    services_by_id = {service["id"]: service for service in component_services}
    components_by_service = {service["id"]: service["component_id"] for service in component_services}
    for entry in maintenance_log:
        entry["component_id"] = components_by_service.get(entry["service_id"])
        service = services_by_id.get(entry["service_id"])
        if service:
            entry["service_type"] = service["service_type"]

    return {
        "components": components,
        "component_services": component_services,
        "maintenance_log": maintenance_log,
    }


def write_gear_tracker_data(data: dict) -> None:
    components = data.get("components") or []
    component_services = data.get("component_services") or []
    maintenance_log = data.get("maintenance_log") or []
    with get_conn() as conn:
        with conn.cursor() as cur:
            for component in components:
                parent_gear_id = component["bike_uuid"]
                cur.execute(
                    """INSERT INTO gear (id, name, source)
                       VALUES (%s, %s, 'manual')
                       ON CONFLICT (id) DO UPDATE SET
                           name = coalesce(gear.name, EXCLUDED.name),
                           updated_at = now()""",
                    (parent_gear_id, component.get("bike_name") or parent_gear_id),
                )
                component_gear_id = component.get("linked_gear_uuid") or component["id"]
                cur.execute(
                    """INSERT INTO gear (id, name, source)
                       VALUES (%s, %s, 'manual')
                       ON CONFLICT (id) DO UPDATE SET
                           name = EXCLUDED.name,
                           updated_at = now()""",
                    (component_gear_id, component["name"]),
                )

            cur.execute("DELETE FROM bike_component_service_logs")
            cur.execute("DELETE FROM bike_component_services")
            cur.execute("DELETE FROM bike_components")

            component_ids = {component["id"] for component in components}
            for component in components:
                component_type = component.get("component_type") or component.get("name") or "component"
                component_gear_id = component.get("linked_gear_uuid") or component["id"]
                cur.execute(
                    """INSERT INTO bike_components
                           (id, gear_id, parent_gear_id, component_type,
                            service_interval_meters, notify,
                            install_date, install_usage_meters, notes)
                              VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (
                        component["id"],
                        component_gear_id,
                        component["bike_uuid"],
                        component_type,
                        _km_to_meters(component.get("maintenance_interval_km")),
                        component.get("notify", True),
                        component["install_date"],
                        _km_to_meters(component.get("install_distance_km") or 0),
                        component.get("notes"),
                    ),
                )

            for service in component_services:
                if service.get("component_id") not in component_ids:
                    continue
                cur.execute(
                    """INSERT INTO bike_component_services
                           (id, bike_component_id, service_type,
                            service_interval_meters, notify, notes)
                       VALUES (%s, %s, %s, %s, %s, %s)""",
                    (
                        service["id"],
                        service["component_id"],
                        service["service_type"],
                        _km_to_meters(service.get("service_interval_km")),
                        service.get("notify", True),
                        service.get("notes"),
                    ),
                )

            service_ids = {service["id"] for service in component_services}
            for entry in maintenance_log:
                service_id = entry.get("service_id")
                if service_id not in service_ids:
                    continue
                cur.execute(
                    """INSERT INTO bike_component_service_logs
                           (id, bike_component_service_id, service_date,
                            service_datetime, service_type, usage_meters, notes)
                       VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                    (
                        entry["id"],
                        service_id,
                        entry["date"],
                        entry.get("service_datetime"),
                        entry["action"],
                        _km_to_meters(entry.get("distance_at_service_km") or 0),
                        entry.get("notes"),
                    ),
                )


# ── WRITE OPERATIONS (used by the sync job) ──────────────────────────────────

def upsert_daily_metric(date_str: str, **kwargs):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO daily_metrics (metric_date, resting_hr, hrv,
                       sleep_score, stress, steps, training_load,
                       body_battery_wake, body_battery_drain,
                       sleep_data, health_data, readiness_data,
                       training_data, training_status_data)
                   VALUES (%(date)s, %(rhr)s, %(hrv)s, %(sleep_score)s,
                       %(stress)s, %(steps)s, %(training_load)s,
                       %(bb_wake)s, %(bb_drain)s,
                       %(sleep_data)s, %(health_data)s,
                       %(readiness_data)s, %(training_data)s,
                       %(training_status_data)s)
                   ON CONFLICT (metric_date) DO UPDATE SET
                       resting_hr = EXCLUDED.resting_hr,
                       hrv = EXCLUDED.hrv,
                       sleep_score = EXCLUDED.sleep_score,
                       stress = EXCLUDED.stress,
                       steps = EXCLUDED.steps,
                       training_load = EXCLUDED.training_load,
                       body_battery_wake = EXCLUDED.body_battery_wake,
                       body_battery_drain = EXCLUDED.body_battery_drain,
                       sleep_data = EXCLUDED.sleep_data,
                       health_data = EXCLUDED.health_data,
                       readiness_data = EXCLUDED.readiness_data,
                       training_data = EXCLUDED.training_data,
                       training_status_data = EXCLUDED.training_status_data,
                       synced_at = now()""",
                {
                    "date": date_str,
                    "rhr": kwargs.get("rhr"),
                    "hrv": kwargs.get("hrv"),
                    "sleep_score": kwargs.get("sleep_score"),
                    "stress": kwargs.get("stress"),
                    "steps": kwargs.get("steps"),
                    "training_load": kwargs.get("training_load"),
                    "bb_wake": kwargs.get("body_battery_wake"),
                    "bb_drain": kwargs.get("body_battery_drain"),
                    "sleep_data": Jsonb(kwargs.get("sleep_data")),
                    "health_data": Jsonb(kwargs.get("health_data")),
                    "readiness_data": Jsonb(kwargs.get("readiness_data")),
                    "training_data": Jsonb(kwargs.get("training_data")),
                    "training_status_data": Jsonb(kwargs.get("training_status_data")),
                },
            )


# Bumped whenever an activity is added or removed, so caches of past weeks
# (tools/dashboard.py) can tell their copy is out of date — a sync runs in a
# separate process, so it can't clear the web server's memory itself.
ACTIVITIES_CHANGED_KEY = "activities_changed_at"


def _mark_activities_changed(cur):
    cur.execute(
        """INSERT INTO app_settings (key, value) VALUES (%s, to_jsonb(clock_timestamp()))
           ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()""",
        (ACTIVITIES_CHANGED_KEY,),
    )


def get_activities_changed_at() -> str | None:
    """When an activity was last added or removed (an ISO timestamp), or None."""
    return get_setting(ACTIVITIES_CHANGED_KEY)


def upsert_activity(garmin_id: int, **kwargs) -> bool:
    """Insert or refresh a synced activity. True when it's new — the first
    time this activity has been synced (xmax is 0 only on a fresh insert)."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO activities
                       (garmin_id, activity_date, activity_type, name,
                        distance_km, duration_min, avg_hr, training_load, summary)
                   VALUES (%(id)s, %(date)s, %(type)s, %(name)s,
                       %(dist)s, %(dur)s, %(hr)s, %(load)s, %(summary)s)
                   ON CONFLICT (garmin_id) DO UPDATE SET
                       name = EXCLUDED.name,
                       summary = EXCLUDED.summary,
                       synced_at = now()
                   RETURNING (xmax = 0) AS inserted""",
                {
                    "id": garmin_id,
                    "date": kwargs.get("activity_date"),
                    "type": kwargs.get("activity_type"),
                    "name": kwargs.get("name"),
                    "dist": kwargs.get("distance_km"),
                    "dur": kwargs.get("duration_min"),
                    "hr": kwargs.get("avg_hr"),
                    "load": kwargs.get("training_load"),
                    "summary": Jsonb(kwargs.get("summary")),
                },
            )
            row = cur.fetchone()
            inserted = bool(row and row[0])
            if inserted:
                _mark_activities_changed(cur)
            return inserted


def delete_activities_not_in(keep_ids: list[int], start: str | None = None,
                             end: str | None = None, after: str | None = None) -> list[int]:
    """Delete the synced activities in a window that aren't in ``keep_ids`` —
    ones since deleted from Garmin Connect — with their details, best efforts
    and overrides. The window is ``start`` (inclusive) to ``end`` (exclusive),
    or strictly ``after`` a timestamp. A planned workout they completed stays
    ticked but loses its link, so the next sync can attach a replacement.
    Returns the deleted ids."""
    if start is None and after is None:
        raise ValueError("delete_activities_not_in needs start or after")
    where = ["NOT (garmin_id = ANY(%(keep)s))"]
    if start is not None:
        where.append("activity_date >= %(start)s")
    if end is not None:
        where.append("activity_date < %(end)s")
    if after is not None:
        where.append("activity_date > %(after)s")
    params = {"keep": list(keep_ids), "start": start, "end": end, "after": after}
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(f"SELECT garmin_id FROM activities WHERE {' AND '.join(where)} FOR UPDATE", params)
            removed = [row[0] for row in cur.fetchall()]
            if not removed:
                return []
            # Dependents first: databases created from the performance guide's
            # schema have activity_details referencing activities.
            for table in ("activity_details", "activity_best_efforts", "activity_overrides"):
                cur.execute(f"DELETE FROM {table} WHERE garmin_id = ANY(%s)", (removed,))
            cur.execute(
                """UPDATE training_plan_workout_state SET activity_id = NULL, updated_at = now()
                   WHERE activity_id = ANY(%s)""",
                (removed,),
            )
            cur.execute("DELETE FROM activities WHERE garmin_id = ANY(%s)", (removed,))
            _mark_activities_changed(cur)
            return removed


def get_activity_ids_needing_detail(limit: int = 10) -> list[int]:
    """Activity ids with no detail row yet, or whose detail predates the
    parent activity's last sync, most recent activity first."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT a.garmin_id
                   FROM activities a
                   LEFT JOIN activity_details d ON d.garmin_id = a.garmin_id
                   WHERE d.garmin_id IS NULL OR d.synced_at < a.synced_at
                   ORDER BY a.activity_date DESC
                   LIMIT %s""",
                (limit,),
            )
            return [row[0] for row in cur.fetchall()]


def get_recent_activity_ids(limit: int = 10) -> list[int]:
    """The N most recent activity ids, regardless of whether their detail row
    already exists or is current — used by sync_garmin.py's --overwrite to
    force a re-fetch (e.g. after get_activity_detail_row starts extracting a
    field that a previous sync predates, like hr_zones or sub_activities)."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT garmin_id FROM activities ORDER BY activity_date DESC LIMIT %s",
                (limit,),
            )
            return [row[0] for row in cur.fetchall()]


def upsert_activity_detail(garmin_id: int, detail: dict, route: list | None):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO activity_details (garmin_id, detail, route)
                   VALUES (%s, %s, %s)
                   ON CONFLICT (garmin_id) DO UPDATE SET
                       detail = EXCLUDED.detail,
                       route = EXCLUDED.route,
                       synced_at = now()""",
                (garmin_id, Jsonb(detail), Jsonb(route) if route is not None else None),
            )
            _replace_best_efforts(cur, garmin_id, (detail or {}).get("best_efforts") or [])


def _replace_best_efforts(cur, garmin_id: int, efforts: list[dict]):
    """Index an activity's best efforts (from its detail row), dated by the
    activity's local start date."""
    cur.execute("DELETE FROM activity_best_efforts WHERE garmin_id = %s", (garmin_id,))
    for effort in efforts:
        cur.execute(
            """INSERT INTO activity_best_efforts
                   (garmin_id, sport, record_type, value, activity_date)
               SELECT %(id)s, %(sport)s, %(type)s, %(value)s,
                      (SELECT COALESCE(substring(summary ->> 'date', 1, 10)::date,
                                       activity_date::date)
                       FROM activities WHERE garmin_id = %(id)s)
               ON CONFLICT (garmin_id, record_type) DO UPDATE SET
                   value = EXCLUDED.value, activity_date = EXCLUDED.activity_date""",
            {"id": garmin_id, "sport": effort["sport"], "type": effort["record_type"],
             "value": effort["value"]},
        )


def _record_changed(old: dict, rec: dict) -> bool:
    old_value, new_value = old.get("value_raw"), rec.get("value_raw")
    if old_value is None or new_value is None:
        return old_value != new_value
    return abs(float(old_value) - float(new_value)) > 1e-6 or old.get("activity_id") != rec.get("activity_id")


def upsert_personal_records(records: dict):
    """Store the current records. When one changes, the value it replaced is
    logged to personal_record_history first — Garmin only ever returns the
    current best, so this log is the only record of the improvement."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT sport, record_type, value_raw, value_formatted, record_date, activity_id "
                        "FROM personal_records")
            existing = {(r["sport"], r["record_type"]): r for r in cur.fetchall()}
            for sport, recs in records.items():
                for rec in recs:
                    old = existing.get((sport, rec.get("label")))
                    if old is not None and _record_changed(old, rec):
                        cur.execute(
                            """INSERT INTO personal_record_history
                                   (sport, record_type, value_raw, value_formatted, record_date,
                                    activity_id, previous_value_raw, previous_formatted,
                                    previous_record_date)
                               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                            (sport, rec.get("label"), rec.get("value_raw"), rec.get("value_formatted"),
                             _date_prefix(rec.get("date")), rec.get("activity_id"), old["value_raw"],
                             old["value_formatted"], old["record_date"]),
                        )
                    cur.execute(
                        """INSERT INTO personal_records
                               (sport, record_type, value_raw, value_formatted,
                                record_date, activity_id)
                           VALUES (%s, %s, %s, %s, %s, %s)
                           ON CONFLICT (sport, record_type) DO UPDATE SET
                               value_raw = EXCLUDED.value_raw,
                               value_formatted = EXCLUDED.value_formatted,
                               record_date = EXCLUDED.record_date,
                               activity_id = EXCLUDED.activity_id,
                               synced_at = now()""",
                        (sport, rec.get("label"), rec.get("value_raw"),
                         rec.get("value_formatted"), rec.get("date"),
                         rec.get("activity_id")),
                    )


def upsert_athlete_profile(profile_data: dict):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO athlete_profile (id, profile_data)
                   VALUES (1, %s)
                   ON CONFLICT (id) DO UPDATE SET
                       profile_data = EXCLUDED.profile_data,
                       synced_at = now()""",
                (Jsonb(profile_data),),
            )


def upsert_active_goals(goals_data: list):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO active_goals (goals_data) VALUES (%s)",
                (Jsonb(goals_data),),
            )


def upsert_gear_items(gear_items: list[dict]):
    with get_conn() as conn:
        with conn.cursor() as cur:
            for item in gear_items:
                gear_id = item.get("uuid")
                if not gear_id:
                    continue
                cur.execute(
                    """INSERT INTO gear
                           (id, name, type, status, usage_meters,
                            lifespan_meters, created_date, retired_date,
                            source, raw_data, last_synced)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s,
                               'garmin', %s, now())
                       ON CONFLICT (id) DO UPDATE SET
                           name = EXCLUDED.name,
                           type = EXCLUDED.type,
                           status = EXCLUDED.status,
                           usage_meters = EXCLUDED.usage_meters,
                           lifespan_meters = EXCLUDED.lifespan_meters,
                           created_date = EXCLUDED.created_date,
                           retired_date = EXCLUDED.retired_date,
                           source = EXCLUDED.source,
                           raw_data = EXCLUDED.raw_data,
                           last_synced = now(),
                           updated_at = now()""",
                    (
                        gear_id,
                        item.get("name") or gear_id,
                        item.get("activity_type"),
                        item.get("status"),
                        _km_to_meters(item.get("distance_km")),
                        _km_to_meters(item.get("max_distance_km")),
                        _date_prefix(item.get("date_begin")),
                        _date_prefix(item.get("date_end")),
                        Jsonb(item),
                    ),
                )


def update_sync_state(data_type: str, last_date: str, status: str = "ok",
                      error: str | None = None):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE sync_state
                   SET last_synced_date = %s, last_sync_time = now(),
                       status = %s, error_message = %s
                   WHERE data_type = %s""",
                (last_date, status, error, data_type),
            )


# ── SYNC RUNS (started from Settings → Garmin Sync) ───────────────────────────
# One row per sync_garmin.py run started from the web app (tools/sync_runner.py).
# The output is streamed in as it runs, so any page load — on any replica —
# can show a run's progress; heartbeat_at going quiet means the server that
# ran it went away mid-run.
SYNC_RUNS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS sync_runs (
        id                SERIAL PRIMARY KEY,
        options           JSONB NOT NULL DEFAULT '{}'::jsonb,
        argv              JSONB NOT NULL DEFAULT '[]'::jsonb,
        status            TEXT NOT NULL DEFAULT 'running'
                          CHECK (status IN ('running', 'succeeded', 'failed', 'cancelled', 'interrupted')),
        exit_code         INTEGER,
        log               TEXT NOT NULL DEFAULT '',
        cancel_requested  BOOLEAN NOT NULL DEFAULT FALSE,
        started_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
        heartbeat_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
        finished_at       TIMESTAMPTZ
    );
    CREATE INDEX IF NOT EXISTS idx_sync_runs_started ON sync_runs (started_at DESC);
"""

# Keep the newest output when a run's log grows past this (a full history
# backfill logs a line or two per activity).
SYNC_LOG_MAX_CHARS = 400_000
_SYNC_RUN_COLUMNS = """id, options, argv, status, exit_code, cancel_requested,
    started_at, heartbeat_at, finished_at"""


def create_sync_run(options: dict, argv: list[str], stale_after_s: int) -> dict | None:
    """Start a run's row, or None when another run is still going. A running
    row whose heartbeat stopped more than ``stale_after_s`` ago is first
    marked interrupted, so a crashed server never blocks new runs."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("LOCK TABLE sync_runs IN SHARE ROW EXCLUSIVE MODE")
            _expire_stale_sync_runs(cur, stale_after_s)
            cur.execute("SELECT 1 FROM sync_runs WHERE status = 'running'")
            if cur.fetchone():
                return None
            cur.execute(
                f"""INSERT INTO sync_runs (options, argv) VALUES (%s, %s)
                    RETURNING {_SYNC_RUN_COLUMNS}""",
                (Jsonb(options), Jsonb(argv)),
            )
            return cur.fetchone()


def _expire_stale_sync_runs(cur, stale_after_s: int):
    cur.execute(
        """UPDATE sync_runs SET status = 'interrupted', finished_at = heartbeat_at,
               log = log || E'\\n[The server running this sync stopped before it finished.]\\n'
           WHERE status = 'running' AND heartbeat_at < now() - make_interval(secs => %s)""",
        (stale_after_s,),
    )


def append_sync_run_log(run_id: int, text: str) -> bool:
    """Add output to a run and beat its heartbeat. Returns whether a cancel
    has been asked for."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE sync_runs SET log = right(log || %s, %s), heartbeat_at = now()
                   WHERE id = %s RETURNING cancel_requested""",
                (text, SYNC_LOG_MAX_CHARS, run_id),
            )
            row = cur.fetchone()
            return bool(row and row[0])


def finish_sync_run(run_id: int, status: str, exit_code: int | None, text: str = ""):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE sync_runs SET status = %s, exit_code = %s, finished_at = now(),
                       heartbeat_at = now(), log = right(log || %s, %s)
                   WHERE id = %s""",
                (status, exit_code, text, SYNC_LOG_MAX_CHARS, run_id),
            )


def request_sync_run_cancel(run_id: int) -> bool:
    """Flag a running run to stop; the server running it acts on its next
    heartbeat. False when the run isn't running."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE sync_runs SET cancel_requested = TRUE WHERE id = %s AND status = 'running'",
                (run_id,),
            )
            return cur.rowcount > 0


def list_sync_runs(limit: int, stale_after_s: int) -> list[dict]:
    """The newest runs first, without their logs."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            _expire_stale_sync_runs(cur, stale_after_s)
            cur.execute(
                f"SELECT {_SYNC_RUN_COLUMNS} FROM sync_runs ORDER BY started_at DESC, id DESC LIMIT %s",
                (limit,),
            )
            return cur.fetchall()


def get_sync_run(run_id: int) -> dict | None:
    """One run with its log."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(f"SELECT {_SYNC_RUN_COLUMNS}, log FROM sync_runs WHERE id = %s", (run_id,))
            return cur.fetchone()


# ── TRAINING PLANS ────────────────────────────────────────────────────────────

_PLAN_COLUMNS = "id, status, plan, version, created_at, updated_at, archived_at"


def get_training_plan(plan_id: str | None = None) -> dict | None:
    """One plan row (with its JSON), or the active plan when no id is given."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            if plan_id is None:
                cur.execute(f"SELECT {_PLAN_COLUMNS} FROM training_plans WHERE status = 'active'")
            else:
                cur.execute(f"SELECT {_PLAN_COLUMNS} FROM training_plans WHERE id = %s", (plan_id,))
            return cur.fetchone()


def list_training_plans() -> list[dict]:
    """Every plan without its JSON body: the active one, then future plans by
    start date, then archived ones newest first."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT id, status, version, created_at, updated_at, archived_at,
                          plan->'meta'->>'event' AS event,
                          plan->'meta'->>'athlete' AS athlete,
                          plan->'meta'->>'planStartDate' AS start_date,
                          plan->'meta'->>'planEndDate' AS end_date
                   FROM training_plans
                   ORDER BY CASE status WHEN 'active' THEN 0 WHEN 'future' THEN 1 ELSE 2 END,
                            CASE WHEN status = 'future' THEN plan->'meta'->>'planStartDate' END,
                            updated_at DESC"""
            )
            return cur.fetchall()


def _archive_other_active(cur, plan_id: str) -> None:
    cur.execute(
        """UPDATE training_plans SET status = 'archived', archived_at = now()
           WHERE status = 'active' AND id <> %s""",
        (plan_id,),
    )


def save_uploaded_training_plan(plan_id: str, plan: dict, summary: str, activate: bool = True) -> dict:
    """Insert a new plan, or replace an existing one's content. Writes a revision.

    ``activate`` makes it the active plan (archiving whichever was active).
    Otherwise a new plan is stored as a future plan, and an existing one keeps
    its status — except an archived one, which comes back as a future plan.
    """
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            if activate:
                _archive_other_active(cur, plan_id)
            cur.execute(
                f"""INSERT INTO training_plans (id, status, plan, version)
                    VALUES (%(id)s, %(status)s, %(plan)s, 1)
                    ON CONFLICT (id) DO UPDATE SET
                        plan = EXCLUDED.plan,
                        status = CASE WHEN %(activate)s THEN 'active'
                                      WHEN training_plans.status = 'archived' THEN 'future'
                                      ELSE training_plans.status END,
                        archived_at = NULL,
                        version = training_plans.version + 1,
                        updated_at = now()
                    RETURNING {_PLAN_COLUMNS}""",
                {"id": plan_id, "plan": Jsonb(plan), "activate": activate,
                 "status": "active" if activate else "future"},
            )
            row = cur.fetchone()
            _insert_revision(cur, row, "upload", summary)
            return row


class PlanExists(Exception):
    """create_training_plan found the id taken and was told not to replace it."""

    def __init__(self, status: str):
        super().__init__(status)
        self.status = status


class PlanIsActive(Exception):
    """create_training_plan never touches the active plan."""


class IdempotencyKeyReused(Exception):
    """The key was already used for a different request."""


def get_idempotent_result(key: str) -> dict | None:
    """{request_hash, result} recorded for an idempotency key, or None."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT request_hash, result FROM training_plan_idempotency WHERE key = %s", (key,))
            return cur.fetchone()


def create_training_plan(plan_id: str, plan: dict, status: str, summary: str, replace: bool,
                         build_result, idempotency_key: str | None = None,
                         request_hash: str | None = None) -> tuple[dict | None, dict, bool]:
    """Create a plan (revision 1), or with ``replace`` swap an existing
    future/archived plan's content (a new revision), in one transaction.

    ``status`` is future or archived — this never activates a plan and never
    touches the active one. ``build_result(row, outcome)`` makes the response
    ("created" / "replaced"); it is stored under ``idempotency_key`` in the
    same transaction, so a retry with the same key and ``request_hash`` gets it
    back with ``replayed`` True instead of writing again.

    Returns (row, result, replayed); row is None when replayed. Raises
    PlanExists, PlanIsActive or IdempotencyKeyReused — all before any write.
    """
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            if idempotency_key:
                # Two calls with one key take turns, so the second sees the first's record.
                cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (idempotency_key,))
                cur.execute("SELECT request_hash, result FROM training_plan_idempotency WHERE key = %s",
                            (idempotency_key,))
                found = cur.fetchone()
                if found:
                    if found["request_hash"] != request_hash:
                        raise IdempotencyKeyReused(idempotency_key)
                    return None, found["result"], True
            cur.execute("SELECT status FROM training_plans WHERE id = %s FOR UPDATE", (plan_id,))
            current = cur.fetchone()
            if current is not None and not replace:
                raise PlanExists(current["status"])
            if current is not None and current["status"] == "active":
                raise PlanIsActive(plan_id)
            try:
                if current is None:
                    cur.execute(
                        f"""INSERT INTO training_plans (id, status, plan, version, archived_at)
                            VALUES (%s, %s, %s, 1, CASE WHEN %s = 'archived' THEN now() END)
                            RETURNING {_PLAN_COLUMNS}""",
                        (plan_id, status, Jsonb(plan), status),
                    )
                else:
                    cur.execute(
                        f"""UPDATE training_plans
                            SET plan = %s, status = %s, version = version + 1, updated_at = now(),
                                archived_at = CASE WHEN %s = 'archived' THEN coalesce(archived_at, now()) END
                            WHERE id = %s
                            RETURNING {_PLAN_COLUMNS}""",
                        (Jsonb(plan), status, status, plan_id),
                    )
            except psycopg.errors.UniqueViolation:   # another call created it first
                raise PlanExists("future") from None
            row = cur.fetchone()
            _insert_revision(cur, row, "upload", summary)
            result = build_result(row, "created" if current is None else "replaced")
            if idempotency_key:
                cur.execute(
                    """INSERT INTO training_plan_idempotency (key, plan_id, request_hash, result)
                       VALUES (%s, %s, %s, %s)""",
                    (idempotency_key, plan_id, request_hash, Jsonb(result)),
                )
            return row, result, False


def _insert_revision(cur, row: dict, source: str, summary: str) -> None:
    cur.execute(
        """INSERT INTO training_plan_revisions (plan_id, version, plan, source, summary)
           VALUES (%s, %s, %s, %s, %s)""",
        (row["id"], row["version"], Jsonb(row["plan"]), source, summary),
    )


def update_training_plan(plan_id: str, mutate, source: str) -> dict:
    """Read-modify-write one plan under a row lock.

    ``mutate(plan) -> (new_plan, summary)`` gets the stored JSON and may raise
    to abort (nothing is written). Bumps the version and writes a revision.
    Raises LookupError when the plan doesn't exist.
    """
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT plan FROM training_plans WHERE id = %s FOR UPDATE", (plan_id,))
            current = cur.fetchone()
            if current is None:
                raise LookupError(plan_id)
            new_plan, summary = mutate(current["plan"])
            cur.execute(
                f"""UPDATE training_plans
                    SET plan = %s, version = version + 1, updated_at = now()
                    WHERE id = %s
                    RETURNING {_PLAN_COLUMNS}""",
                (Jsonb(new_plan), plan_id),
            )
            row = cur.fetchone()
            _insert_revision(cur, row, source, summary)
            return row


def set_training_plan_status(plan_id: str, status: str) -> bool:
    """Activate (archiving the current active plan), mark as future, or
    archive a plan."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM training_plans WHERE id = %s FOR UPDATE", (plan_id,))
            if cur.fetchone() is None:
                return False
            if status == "active":
                _archive_other_active(cur, plan_id)
                cur.execute(
                    """UPDATE training_plans SET status = 'active', archived_at = NULL
                       WHERE id = %s""",
                    (plan_id,),
                )
            elif status == "future":
                cur.execute(
                    """UPDATE training_plans SET status = 'future', archived_at = NULL
                       WHERE id = %s""",
                    (plan_id,),
                )
            else:
                cur.execute(
                    """UPDATE training_plans
                       SET status = 'archived', archived_at = coalesce(archived_at, now())
                       WHERE id = %s""",
                    (plan_id,),
                )
            return cur.rowcount > 0


def delete_training_plan(plan_id: str) -> bool:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM training_plans WHERE id = %s", (plan_id,))
            return cur.rowcount > 0


def list_training_plan_revisions(plan_id: str, limit: int = 100) -> list[dict]:
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT version, source, summary, created_at
                   FROM training_plan_revisions
                   WHERE plan_id = %s
                   ORDER BY version DESC
                   LIMIT %s""",
                (plan_id, limit),
            )
            return cur.fetchall()


def last_upload_version(plan_id: str) -> int | None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT max(version) FROM training_plan_revisions
                   WHERE plan_id = %s AND source = 'upload'""",
                (plan_id,),
            )
            return cur.fetchone()[0]


def get_training_plan_revision(plan_id: str, version: int) -> dict | None:
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT version, plan, source, summary, created_at
                   FROM training_plan_revisions
                   WHERE plan_id = %s AND version = %s""",
                (plan_id, version),
            )
            return cur.fetchone()


def get_workout_states(plan_id: str) -> dict[str, dict]:
    """{workout_id: state row} for every workout with tracked state."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT workout_id, completed, completed_at, activity_id, notes,
                          garmin_workout_id, garmin_scheduled_date, skipped, skipped_at,
                          skipped_auto, skip_reason, updated_at
                   FROM training_plan_workout_state WHERE plan_id = %s""",
                (plan_id,),
            )
            return {row["workout_id"]: row for row in cur.fetchall()}


def get_plans_with_completion(plan_ids: list[str]) -> tuple[list[dict], dict[str, set[str]]]:
    """The season timeline's data in two queries on one connection: these plans
    (with their JSON) and {plan_id: completed workout ids}."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(f"SELECT {_PLAN_COLUMNS} FROM training_plans WHERE id = ANY(%s)", (list(plan_ids),))
            rows = cur.fetchall()
            cur.execute(
                """SELECT plan_id, workout_id FROM training_plan_workout_state
                   WHERE completed AND plan_id = ANY(%s)""",
                ([r["id"] for r in rows],),
            )
            done: dict[str, set[str]] = {}
            for r in cur.fetchall():
                done.setdefault(r["plan_id"], set()).add(r["workout_id"])
            return rows, done



# ── SEASONS ───────────────────────────────────────────────────────────────────

_SEASON_COLUMNS = ("id, name, start_date::text AS start_date, end_date::text AS end_date, status, "
                   "goals, objectives, plan_goal_races, created_at, updated_at")
_RACE_COLUMNS = ("id, season_id, name, race_date::text AS race_date, priority, race_type, "
                 "goal, location, url, notes")


def _with_children(cur, seasons: list[dict]) -> list[dict]:
    """Each season row with its ``races`` (by date) and the ``plan_ids`` linked to it."""
    ids = [s["id"] for s in seasons]
    cur.execute(f"SELECT {_RACE_COLUMNS} FROM season_races WHERE season_id = ANY(%s) ORDER BY race_date, id", (ids,))
    races: dict[str, list[dict]] = {}
    for r in cur.fetchall():
        races.setdefault(r["season_id"], []).append(r)
    cur.execute("SELECT id, season_id FROM training_plans WHERE season_id = ANY(%s) ORDER BY id", (ids,))
    plans: dict[str, list[str]] = {}
    for r in cur.fetchall():
        plans.setdefault(r["season_id"], []).append(r["id"])
    return [{**s, "races": races.get(s["id"], []), "plan_ids": plans.get(s["id"], [])} for s in seasons]


def list_seasons() -> list[dict]:
    """Every season with its races and linked plan ids; active ones first, newest start first."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(f"SELECT {_SEASON_COLUMNS} FROM seasons "
                        "ORDER BY (status = 'archived'), start_date DESC, id")
            return _with_children(cur, cur.fetchall())


def get_season(season_id: str) -> dict | None:
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(f"SELECT {_SEASON_COLUMNS} FROM seasons WHERE id = %s", (season_id,))
            row = cur.fetchone()
            return _with_children(cur, [row])[0] if row else None


def save_season(row: dict) -> None:
    """Insert or replace a season's own fields (not its races or plan links)."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO seasons (id, name, start_date, end_date, status, goals, objectives, plan_goal_races)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (id) DO UPDATE SET
                       name = EXCLUDED.name, start_date = EXCLUDED.start_date, end_date = EXCLUDED.end_date,
                       status = EXCLUDED.status, goals = EXCLUDED.goals, objectives = EXCLUDED.objectives,
                       plan_goal_races = EXCLUDED.plan_goal_races, updated_at = now()""",
                (row["id"], row["name"], row["start_date"], row["end_date"], row["status"],
                 Jsonb(row["goals"]), Jsonb(row["objectives"]), Jsonb(row["plan_goal_races"])),
            )


def save_season_race(row: dict) -> None:
    """Insert or replace one race of a season."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO season_races (id, season_id, name, race_date, priority, race_type,
                                             goal, location, url, notes)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (id) DO UPDATE SET
                       name = EXCLUDED.name, race_date = EXCLUDED.race_date, priority = EXCLUDED.priority,
                       race_type = EXCLUDED.race_type, goal = EXCLUDED.goal, location = EXCLUDED.location,
                       url = EXCLUDED.url, notes = EXCLUDED.notes, updated_at = now()""",
                (row["id"], row["season_id"], row["name"], row["race_date"], row["priority"], row["race_type"],
                 row["goal"], row["location"], row["url"], row["notes"]),
            )


def delete_season_race(season_id: str, race_id: str) -> bool:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM season_races WHERE id = %s AND season_id = %s", (race_id, season_id))
            return cur.rowcount > 0


def set_plan_season(plan_id: str, season_id: str | None) -> bool:
    """Link a plan to a season (None unlinks). False when there is no such plan."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE training_plans SET season_id = %s WHERE id = %s", (season_id, plan_id))
            return cur.rowcount > 0


def get_active_plan_goal_race() -> dict | None:
    """The race the active plan's season names as that plan's goal race, or None."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"""SELECT r.id, r.season_id, r.name, r.race_date::text AS race_date, r.priority,
                           r.race_type, r.goal, r.location, r.url, r.notes
                    FROM training_plans p
                    JOIN seasons s ON s.id = p.season_id
                    JOIN season_races r ON r.season_id = s.id AND r.id = s.plan_goal_races ->> p.id
                    WHERE p.status = 'active'"""
            )
            return cur.fetchone()


def get_plan_seasons() -> dict[str, str]:
    """{plan_id: season_id} for every linked plan."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, season_id FROM training_plans WHERE season_id IS NOT NULL")
            return {pid: sid for pid, sid in cur.fetchall()}


_STATE_FIELDS = ("completed", "completed_at", "activity_id", "notes",
                 "garmin_workout_id", "garmin_scheduled_date", "skipped", "skipped_at", "skipped_auto", "skip_reason")


def upsert_workout_state(plan_id: str, workout_id: str, **fields) -> dict:
    """Set some of a workout's state fields, leaving the others untouched."""
    unknown = set(fields) - set(_STATE_FIELDS)
    if unknown:
        raise ValueError(f"Unknown workout state fields: {sorted(unknown)}")
    columns = list(fields)
    values = [fields[c] for c in columns]
    insert_cols = ", ".join(["plan_id", "workout_id", *columns])
    placeholders = ", ".join(["%s"] * (2 + len(columns)))
    updates = ", ".join([*(f"{c} = EXCLUDED.{c}" for c in columns), "updated_at = now()"])
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"""INSERT INTO training_plan_workout_state ({insert_cols})
                    VALUES ({placeholders})
                    ON CONFLICT (plan_id, workout_id) DO UPDATE SET {updates}
                    RETURNING workout_id, completed, completed_at, activity_id, notes,
                              garmin_workout_id, garmin_scheduled_date, skipped, skipped_at,
                              skipped_auto, skip_reason, updated_at""",
                (plan_id, workout_id, *values),
            )
            return cur.fetchone()


def auto_skip_workouts(plan_id: str, workout_ids: list[str]) -> list[str]:
    """Mark these workouts skipped automatically, unless they were completed
    or a skip was already decided in the meantime. Returns the ids skipped."""
    if not workout_ids:
        return []
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO training_plan_workout_state AS s
                       (plan_id, workout_id, skipped, skipped_at, skipped_auto)
                   SELECT %s, wid, TRUE, now(), TRUE FROM unnest(%s::text[]) AS wid
                   ON CONFLICT (plan_id, workout_id) DO UPDATE
                       SET skipped = TRUE, skipped_at = now(), skipped_auto = TRUE, updated_at = now()
                       WHERE s.skipped IS NULL AND NOT s.completed
                   RETURNING workout_id""",
                (plan_id, list(workout_ids)),
            )
            return [r[0] for r in cur.fetchall()]


def get_activity_brief(garmin_id: int) -> dict | None:
    """Date, type and name of a synced activity (for matching it to a plan)."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT garmin_id, activity_date, activity_type, name
                   FROM activities WHERE garmin_id = %s""",
                (garmin_id,),
            )
            return cur.fetchone()


# ── ACTIVITY REVIEW GATE ─────────────────────────────────────────────────────

def get_workout_activity_check(workout_id: str, day: str, plan_id: str | None = None) -> dict | None:
    """Everything activity_for_workout needs, in one statement: the workout's
    plan id, sport and planned minutes, its completion state and linked
    activity, and the brief (id, type, duration) of the activities on ``day``
    that no workout in the plan has claimed yet. None when the plan (active by default) has no
    workout with that id."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """WITH wk AS (
                       SELECT p.id AS plan_id, w->>'sport' AS sport, w->'durationMinutes' AS planned_minutes
                       FROM training_plans p,
                            jsonb_array_elements(COALESCE(p.plan->'weeks', '[]'::jsonb)) AS weeks(wk),
                            jsonb_array_elements(COALESCE(wk->'days', '[]'::jsonb)) AS days(d),
                            jsonb_array_elements(COALESCE(d->'workouts', '[]'::jsonb)) AS ws(w)
                       WHERE (CASE WHEN %(plan)s::text IS NULL THEN p.status = 'active'
                                   ELSE p.id = %(plan)s END)
                         AND w->>'id' = %(wid)s
                       LIMIT 1
                   )
                   SELECT wk.plan_id, wk.sport, wk.planned_minutes,
                          COALESCE(s.completed, FALSE) AS completed, s.activity_id,
                          COALESCE((
                              SELECT jsonb_agg(jsonb_build_object(
                                         'garmin_id', a.garmin_id, 'activity_type', a.activity_type,
                                         'duration_min', a.duration_min) ORDER BY a.garmin_id)
                              FROM activities a
                              WHERE a.activity_date >= %(d)s::date - 1
                                AND a.activity_date < %(d)s::date + 2
                                AND left(COALESCE(a.summary->>'date', a.activity_date::text), 10) = %(day)s::text
                                AND NOT EXISTS (
                                    SELECT 1 FROM training_plan_workout_state x
                                    WHERE x.plan_id = wk.plan_id AND x.activity_id = a.garmin_id)
                          ), '[]'::jsonb) AS activities
                   FROM wk
                   LEFT JOIN training_plan_workout_state s
                          ON s.plan_id = wk.plan_id AND s.workout_id = %(wid)s""",
                {"wid": workout_id, "day": day, "d": date.fromisoformat(day), "plan": plan_id},
            )
            return cur.fetchone()


_REVIEW_COLUMNS = ("plan_id, workout_id, activity_id, review_date::text AS date, "
                   "created_at, acknowledged_at")


def add_pending_activity_reviews(rows: list[dict]) -> list[dict]:
    """Queue reviews ({plan_id, workout_id, activity_id, date}); a pair that
    was ever queued before is left alone. Returns only the rows added."""
    if not rows:
        return []
    added = []
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            for r in rows:
                cur.execute(
                    f"""INSERT INTO pending_activity_reviews (plan_id, workout_id, activity_id, review_date)
                        VALUES (%s, %s, %s, %s)
                        ON CONFLICT (workout_id, activity_id) DO NOTHING
                        RETURNING {_REVIEW_COLUMNS}""",
                    (r["plan_id"], r["workout_id"], r["activity_id"], r["date"]),
                )
                row = cur.fetchone()
                if row:
                    added.append(row)
    return added


def list_pending_activity_reviews() -> list[dict]:
    """Reviews not yet acknowledged, oldest first."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"""SELECT {_REVIEW_COLUMNS} FROM pending_activity_reviews
                    WHERE acknowledged_at IS NULL ORDER BY review_date, id"""
            )
            return cur.fetchall()


def ack_activity_review(workout_id: str, activity_id: int) -> dict | None:
    """Mark a review acknowledged (keeping the first time if it already was).
    None when no review exists for the pair."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"""UPDATE pending_activity_reviews
                    SET acknowledged_at = COALESCE(acknowledged_at, now())
                    WHERE workout_id = %s AND activity_id = %s
                    RETURNING {_REVIEW_COLUMNS}""",
                (workout_id, activity_id),
            )
            return cur.fetchone()


# ── CALENDAR FEED ─────────────────────────────────────────────────────────────

_CALENDAR_COLUMNS = "default_time, slots, feed_token, token_created_at, updated_at"


def get_calendar_settings() -> dict | None:
    """The calendar-feed settings row, or None before anything was saved."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(f"SELECT {_CALENDAR_COLUMNS} FROM calendar_settings WHERE id = 1")
            return cur.fetchone()


def save_calendar_schedule(default_time: str, slots: list[dict]) -> dict:
    """Store the weekly start-time schedule, keeping the feed token."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"""INSERT INTO calendar_settings (id, default_time, slots)
                    VALUES (1, %s, %s)
                    ON CONFLICT (id) DO UPDATE SET
                        default_time = EXCLUDED.default_time,
                        slots = EXCLUDED.slots,
                        updated_at = now()
                    RETURNING {_CALENDAR_COLUMNS}""",
                (default_time, Jsonb(slots)),
            )
            return cur.fetchone()


def set_calendar_token(token: str | None) -> dict:
    """Publish (a new token) or revoke (None) the calendar feed."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"""INSERT INTO calendar_settings (id, feed_token, token_created_at)
                    VALUES (1, %s, CASE WHEN %s::text IS NULL THEN NULL ELSE now() END)
                    ON CONFLICT (id) DO UPDATE SET
                        feed_token = EXCLUDED.feed_token,
                        token_created_at = EXCLUDED.token_created_at,
                        updated_at = now()
                    RETURNING {_CALENDAR_COLUMNS}""",
                (token, token),
            )
            return cur.fetchone()


# ── DASHBOARD HISTORY (threshold / prediction snapshots, records, efforts) ────

def upsert_threshold_snapshot(snapshot_date: str, source: str, values: dict):
    """Store one day's thresholds for a source ('garmin' or 'plan');
    ``values`` is {metric: value}, None values skipped."""
    rows = [(snapshot_date, source, metric, float(value))
            for metric, value in values.items() if value is not None]
    if not rows:
        return
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO threshold_snapshots (snapshot_date, source, metric, value)
                   VALUES (%s, %s, %s, %s)
                   ON CONFLICT (snapshot_date, source, metric) DO UPDATE SET
                       value = EXCLUDED.value, synced_at = now()""",
                rows,
            )


def get_threshold_snapshots(start_date: str, end_date: str) -> list[dict]:
    """Snapshots from start_date through end_date, oldest first."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT snapshot_date, source, metric, value FROM threshold_snapshots
                   WHERE snapshot_date BETWEEN %s AND %s
                   ORDER BY snapshot_date, source, metric""",
                (start_date, end_date),
            )
            return cur.fetchall()


def upsert_race_predictions(snapshot_date: str, predictions: dict):
    """Store one day's race predictions: {distance: seconds}."""
    rows = [(snapshot_date, distance, int(secs))
            for distance, secs in predictions.items() if secs]
    if not rows:
        return
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO race_prediction_snapshots (snapshot_date, distance, seconds)
                   VALUES (%s, %s, %s)
                   ON CONFLICT (snapshot_date, distance) DO UPDATE SET
                       seconds = EXCLUDED.seconds, synced_at = now()""",
                rows,
            )


def get_race_prediction_snapshots(start_date: str, end_date: str) -> list[dict]:
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT snapshot_date, distance, seconds FROM race_prediction_snapshots
                   WHERE snapshot_date BETWEEN %s AND %s
                   ORDER BY snapshot_date, distance""",
                (start_date, end_date),
            )
            return cur.fetchall()


def get_personal_record_history(since_date: str) -> list[dict]:
    """Record changes whose record date is on or after since_date, newest first."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT sport, record_type, value_raw, value_formatted, record_date,
                          activity_id, previous_value_raw, previous_formatted,
                          previous_record_date, detected_at
                   FROM personal_record_history
                   WHERE record_date >= %s
                   ORDER BY record_date DESC, detected_at DESC""",
                (since_date,),
            )
            return cur.fetchall()


def get_best_efforts(since_date: str) -> list[dict]:
    """Best efforts from activities on or after since_date, newest first."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT e.garmin_id, e.sport, e.record_type, e.value, e.activity_date, a.name
                   FROM activity_best_efforts e
                   LEFT JOIN activities a ON a.garmin_id = e.garmin_id
                   WHERE e.activity_date >= %s
                   ORDER BY e.activity_date DESC""",
                (since_date,),
            )
            return cur.fetchall()


def get_daily_activity_loads(start_date: str, end_date: str) -> dict[str, float]:
    """{local date: summed Garmin training load} for activities from
    start_date through end_date (inclusive), by each activity's local
    start date."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT day, SUM(load) FROM (
                       SELECT COALESCE(substring(summary ->> 'date', 1, 10),
                                       to_char(activity_date, 'YYYY-MM-DD')) AS day,
                              COALESCE(training_load, (summary ->> 'training_load')::real, 0) AS load
                       FROM activities
                       WHERE activity_date >= %s::date - 1 AND activity_date < %s::date + 2
                   ) t
                   WHERE day BETWEEN %s AND %s
                   GROUP BY day""",
                (start_date, end_date, start_date, end_date),
            )
            return {row[0]: float(row[1] or 0) for row in cur.fetchall()}


def get_activity_overrides(garmin_ids: list[int]) -> dict[int, dict]:
    if not garmin_ids:
        return {}
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT garmin_id, is_commute FROM activity_overrides WHERE garmin_id = ANY(%s)",
                (list(garmin_ids),),
            )
            return {row["garmin_id"]: row for row in cur.fetchall()}


def set_commute_override(garmin_id: int, is_commute: bool | None):
    """Mark an activity as a commute (True) or not (False), overriding the
    automatic detection; None removes the override."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            if is_commute is None:
                cur.execute("DELETE FROM activity_overrides WHERE garmin_id = %s", (garmin_id,))
                return
            cur.execute(
                """INSERT INTO activity_overrides (garmin_id, is_commute)
                   VALUES (%s, %s)
                   ON CONFLICT (garmin_id) DO UPDATE SET
                       is_commute = EXCLUDED.is_commute, updated_at = now()""",
                (garmin_id, is_commute),
            )


def get_rides_in_range(start_date: str, end_date: str) -> list[dict]:
    """Rides (any cycling type) from start_date up to (not including)
    end_date, with the summary JSON commute detection reads."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"""SELECT {_ACTIVITY_BRIEF_COLUMNS} FROM activities
                    WHERE activity_date >= %s AND activity_date < %s
                      AND (activity_type ILIKE '%%bik%%' OR activity_type ILIKE '%%cycl%%'
                           OR activity_type ILIKE '%%ride%%')
                    ORDER BY activity_date""",
                (start_date, end_date),
            )
            return cur.fetchall()


def get_setting(key: str):
    """An app setting's JSON value, or None when unset."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM app_settings WHERE key = %s", (key,))
            row = cur.fetchone()
            return row[0] if row else None


def set_setting(key: str, value):
    """Store (value) or clear (None) an app setting."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            if value is None:
                cur.execute("DELETE FROM app_settings WHERE key = %s", (key,))
                return
            cur.execute(
                """INSERT INTO app_settings (key, value) VALUES (%s, %s)
                   ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()""",
                (key, Jsonb(value)),
            )


def list_plan_revisions_for_thresholds() -> list[dict]:
    """Every revision of every plan (oldest first) — the plan-side threshold
    history backfill replays them."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT plan_id, version, plan, created_at FROM training_plan_revisions
                   ORDER BY created_at, plan_id, version"""
            )
            return cur.fetchall()


def get_vo2max_history_from_daily_metrics(start_date: str, end_date: str) -> list[dict]:
    """The VO2max values the daily-metrics sync already stored (in
    training_status_data), per day."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT metric_date,
                          (training_status_data -> 'vo2max' ->> 'running')::real AS running,
                          (training_status_data -> 'vo2max' ->> 'cycling')::real AS cycling
                   FROM daily_metrics
                   WHERE metric_date BETWEEN %s AND %s
                   ORDER BY metric_date""",
                (start_date, end_date),
            )
            return cur.fetchall()


def get_ride_ftp_history(start_date: str, end_date: str) -> list[dict]:
    """The FTP Garmin recorded on each synced ride (activity_details.detail
    ftp), one value per day — the fallback FTP history."""
    with get_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT DISTINCT ON (day) day, ftp FROM (
                       SELECT COALESCE(substring(a.summary ->> 'date', 1, 10),
                                       to_char(a.activity_date, 'YYYY-MM-DD')) AS day,
                              (d.detail ->> 'ftp')::real AS ftp, a.activity_date
                       FROM activities a JOIN activity_details d ON d.garmin_id = a.garmin_id
                       WHERE d.detail ->> 'ftp' IS NOT NULL
                   ) t
                   WHERE day BETWEEN %s AND %s
                   ORDER BY day, activity_date DESC""",
                (start_date, end_date),
            )
            return cur.fetchall()
