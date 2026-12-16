"""
database.py - SQLite layer for Vanguard Knights (RoboCraft 2.0.0).

Creates data/emergency.db, builds the 5 tables and seeds the Nairobi
simulation data (6 hospitals and 18 ambulance units).

Run from the project root:
    python backend\\database.py
"""

import sqlite3
from contextlib import closing
from pathlib import Path

# backend/database.py -> parent is backend/, parent.parent is the project root.
# This works no matter which folder the script is started from.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DB_PATH = PROJECT_ROOT / "data" / "emergency.db"

TABLES = ("hospitals", "ambulances", "incidents", "dispatch_plans", "audit_logs")

# Incident lifecycle (the status column):
#   PENDING   -> triaged, waiting for the plan to be approved
#   ASSIGNED  -> an approved plan sent a unit (the dashboard calls this "dispatched")
#   DEFERRED  -> no unit could be sent yet; waits in the queue with a written reason
#   COMPLETED -> the patient was handed over at the hospital; completed_at holds the UTC moment
#   FILTERED  -> a prank / non-medical call
# A prank / non-medical call is not a medical case: it is stored with status 'FILTERED' and esi_level NULL
# (never 'ESI 5', never 'DEFERRED'), and its rejection reason lives in filter_reason.
INCIDENTS_DDL = """
CREATE TABLE IF NOT EXISTS incidents (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    raw_text              TEXT    NOT NULL,
    esi_level             INTEGER NULL CHECK (esi_level BETWEEN 1 AND 5),
    requires_icu          INTEGER NOT NULL DEFAULT 0 CHECK (requires_icu IN (0, 1)),
    status                TEXT    NOT NULL DEFAULT 'PENDING'
                          CHECK (status IN ('PENDING', 'ASSIGNED', 'DEFERRED', 'COMPLETED', 'FILTERED')),
    assigned_ambulance_id INTEGER NULL,
    assigned_hospital_id  INTEGER NULL,
    deferral_reason       TEXT    NULL,
    filter_reason         TEXT    NULL,
    lat                   REAL    NOT NULL,
    lon                   REAL    NOT NULL,
    created_at            TIMESTAMP DEFAULT CURRENT_TIMESTAMP,  -- stored in UTC
    completed_at          TIMESTAMP NULL,                       -- UTC, set when the status becomes COMPLETED
    -- a filtered call has no clinical level, needs no ICU and never holds a unit or a hospital
    CHECK (status != 'FILTERED' OR (esi_level IS NULL AND requires_icu = 0
                                    AND assigned_ambulance_id IS NULL AND assigned_hospital_id IS NULL))
);
"""

# Ambulance lifecycle (the status column):
#   AVAILABLE -> idle and dispatchable (stationary at its base, or a plan has not picked it yet)
#   BUSY      -> serving an incident (current_incident_id is set)
#   RETURNING -> hand-over done, nothing queued: driving hospital -> base. Still dispatchable; it becomes
#                AVAILABLE when it reaches (lat, lon), which is the unit's permanent BASE.
# While RETURNING, the return leg is tracked in return_route_json ([[lat, lon], ...] hospital -> base),
# return_started_at (UTC) and return_eta_min. All three are NULL in every other status.
AMBULANCE_STATUSES = ("AVAILABLE", "BUSY", "RETURNING")

AMBULANCES_DDL = """
CREATE TABLE IF NOT EXISTS ambulances (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    unit_code           TEXT    UNIQUE NOT NULL,
    status              TEXT    NOT NULL DEFAULT 'AVAILABLE'
                        CHECK (status IN ('AVAILABLE', 'BUSY', 'RETURNING')),
    current_incident_id INTEGER NULL,
    -- Severity of the patient being served. Lets the agent find units on
    -- ESI 4-5 cases that can be reassigned when an ESI 1 case arrives.
    current_esi_level   INTEGER NULL CHECK (current_esi_level BETWEEN 1 AND 5),
    target_hospital_id  INTEGER NULL,
    lat                 REAL    NOT NULL,   -- the unit's permanent base
    lon                 REAL    NOT NULL,
    return_route_json   TEXT    NULL,       -- RETURNING only: road path hospital -> base
    return_started_at   TIMESTAMP NULL,     -- RETURNING only: UTC moment the return leg began
    return_eta_min      REAL    NULL        -- RETURNING only: estimated minutes for the leg (NULL if unknown)
);
"""

# CHECK constraints make SQLite reject invalid values (for example ESI 9),
# so a mistake by the AI agent cannot silently corrupt the data.
SCHEMA = """
CREATE TABLE IF NOT EXISTS hospitals (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    name               TEXT    NOT NULL,
    level              INTEGER NOT NULL CHECK (level IN (4, 5, 6)),
    has_icu            INTEGER NOT NULL CHECK (has_icu IN (0, 1)),
    icu_beds_available INTEGER NOT NULL DEFAULT 0 CHECK (icu_beds_available >= 0),
    lat                REAL    NOT NULL,
    lon                REAL    NOT NULL
);

CREATE TABLE IF NOT EXISTS dispatch_plans (
    plan_id    TEXT PRIMARY KEY NOT NULL,
    status     TEXT NOT NULL DEFAULT 'WAITING_FOR_APPROVAL'
               CHECK (status IN ('WAITING_FOR_APPROVAL', 'APPROVED', 'REJECTED')),
    plan_json  TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    decided_at TIMESTAMP NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id     TEXT NULL,
    action_type TEXT NOT NULL,
    details     TEXT NOT NULL,
    timestamp   TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""

# (name, level, has_icu, icu_beds_available, lat, lon)
# One sector: Upper Hill - Nairobi West - South B - Makadara.
# Facility names are real. Coordinates are from public listings.
# ICU bed counts are SIMULATION values, not live hospital data.
HOSPITALS = [
    ("Kenyatta National Hospital", 6, 1, 5, -1.30111, 36.80722),
    ("Mater Misericordiae Hospital", 5, 1, 4, -1.30694, 36.83472),
    ("The Nairobi West Hospital", 6, 1, 3, -1.30647, 36.82570),
    # No ICU found in public listings; has_icu=0 is a simulation assumption.
    ("Mariakani Cottage Hospital", 4, 0, 0, -1.31028, 36.83083),
    # County facilities. Coordinates come from older "Health Centre" listings.
    ("Makadara Hospital", 4, 0, 0, -1.29665, 36.87281),
    ("Bahati Hospital", 4, 0, 0, -1.28891, 36.86299),
]

# (unit_code, lat, lon) - each unit's permanent BASE, spread across high-demand zones of the Nairobi simulation area.
# Every base lies inside lat [-1.3130, -1.2680] x lon [36.7980, 36.8680] and stays outside the Moi Air Base
# (Eastleigh) exclusion box lat [-1.2840, -1.2680] x lon [36.8540, 36.8750].
AMBULANCES = [
    # Industrial Area / Mlima - Enterprise Rd / Likoni Rd / Lunga Lunga Rd
    ("AMB-01", -1.3050, 36.8470),  # Enterprise Rd / Lunga Lunga Rd junction
    ("AMB-02", -1.3020, 36.8550),  # Enterprise Rd - Kampala Rd side
    ("AMB-03", -1.3085, 36.8585),  # Mlima / Enterprise Rd - southeast industrial corridor
    # Upper Hill / Hurlingham edge / Kenyatta Hospital
    ("AMB-04", -1.2950, 36.8010),  # Hurlingham - Argwings Kodhek Rd
    ("AMB-05", -1.2985, 36.8090),  # Kenyatta Hospital - Ngong Rd / Hospital Rd side
    ("AMB-06", -1.2910, 36.8120),  # Upper Hill - Ragati Rd / Upper Hill Rd side
    # Nairobi West / Madaraka / South B / South C West
    ("AMB-07", -1.3055, 36.8200),  # Madaraka - Lang'ata Rd side
    ("AMB-08", -1.3105, 36.8265),  # Nairobi West - Mombasa Rd / Mukoma Rd side
    ("AMB-09", -1.3050, 36.8335),  # South B - Mfangano / Plains Rd side
    # Makongeni / Jogoo Rd / Bahati / Makadara
    ("AMB-10", -1.2935, 36.8530),  # Makongeni - Jogoo Rd
    ("AMB-11", -1.2915, 36.8625),  # Bahati - Jogoo Rd / Bahati Rd
    # Starehe / CBD / Muthurwa / Landhies Rd
    ("AMB-12", -1.2885, 36.8260),  # Railways - Haile Selassie Ave
    ("AMB-13", -1.2850, 36.8345),  # Muthurwa - Landhies Rd / Racecourse Rd junction
    # Pumwani / Eastleigh (west of the Moi Air Base fence only)
    ("AMB-14", -1.2815, 36.8425),  # Pumwani - Pumwani Rd
    ("AMB-15", -1.2770, 36.8470),  # Eastleigh Section 1 - 1st Avenue
    ("AMB-16", -1.2825, 36.8505),  # Eastleigh Section 3 - 4th Street
    # Ngara / Pangani & South C West
    ("AMB-17", -1.2735, 36.8250),  # Ngara - Ngara Rd / Desai Rd
    ("AMB-18", -1.3085, 36.8095),  # Mbagathi Way / Langata Rd - South C west
]


def get_connection() -> sqlite3.Connection:
    """Return a connection whose rows can be read like dictionaries.

    The caller must close it. Note that `with conn:` only commits or rolls
    back a transaction; it does not close the connection.
    """
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _is_empty(conn: sqlite3.Connection, table: str) -> bool:
    # `table` only ever comes from this file, never from user input.
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def setup_database() -> None:
    """Create missing tables and seed data only into empty tables.

    Safe to call many times (for example on every server start).
    """
    with closing(get_connection()) as conn:
        conn.executescript(INCIDENTS_DDL + AMBULANCES_DDL + SCHEMA)
        _migrate_incidents(conn)    # an older database file keeps its data and gains the FILTERED status
        _add_completed_at(conn)     # ... and the completed_at column (COMPLETED itself was always an allowed status)
        _migrate_ambulances(conn)   # ... and the RETURNING ambulance status + its return-leg columns

        with conn:  # one transaction: all seed rows are saved, or none
            if _is_empty(conn, "hospitals"):
                conn.executemany(
                    "INSERT INTO hospitals "
                    "(name, level, has_icu, icu_beds_available, lat, lon) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    HOSPITALS,
                )

            if _is_empty(conn, "ambulances"):
                # status is not listed, so it defaults to 'AVAILABLE'
                conn.executemany(
                    "INSERT INTO ambulances (unit_code, lat, lon) VALUES (?, ?, ?)",
                    AMBULANCES,
                )


def _migrate_incidents(conn: sqlite3.Connection) -> None:
    """Upgrade an incidents table created before the FILTERED status existed (SQLite cannot alter a CHECK).

    The table is rebuilt with the same ids and data. Prank / non-medical calls an older version had stored as
    DEFERRED + ESI 5 (their reason starts with the fixed "Filtered as non-medical / prank call" text) become
    FILTERED with no ESI level, so old demo data does not keep polluting the deferred counts.
    """
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'incidents'").fetchone()
    if row is None or "'FILTERED'" in row[0]:
        return
    with conn:
        conn.execute("ALTER TABLE incidents RENAME TO incidents_old")
        conn.execute(INCIDENTS_DDL)
        conn.execute(
            "INSERT INTO incidents (id, raw_text, esi_level, requires_icu, status, assigned_ambulance_id, "
            "assigned_hospital_id, deferral_reason, lat, lon, created_at) "
            "SELECT id, raw_text, esi_level, requires_icu, status, assigned_ambulance_id, "
            "assigned_hospital_id, deferral_reason, lat, lon, created_at FROM incidents_old")
        conn.execute("DROP TABLE incidents_old")
        conn.execute(
            "UPDATE incidents SET status = 'FILTERED', esi_level = NULL, requires_icu = 0, "
            "filter_reason = deferral_reason, deferral_reason = NULL "
            "WHERE status = 'DEFERRED' AND deferral_reason LIKE 'Filtered as non-medical / prank call%'")


def _add_completed_at(conn: sqlite3.Connection) -> None:
    """Add incidents.completed_at to a database file created before the column existed.

    SQLite can add a nullable column in place, so no rebuild and no data change is needed. Cases that were
    already COMPLETED keep NULL there (the moment was never recorded). Safe to call on every start.
    """
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(incidents)")}
    if columns and "completed_at" not in columns:
        with conn:
            conn.execute("ALTER TABLE incidents ADD COLUMN completed_at TIMESTAMP NULL")


def _migrate_ambulances(conn: sqlite3.Connection) -> None:
    """Upgrade an ambulances table created before the RETURNING status existed (SQLite cannot alter a CHECK).

    The table is rebuilt with the same ids, unit codes, positions and statuses, so no data is lost and every
    incident's assigned_ambulance_id keeps pointing at the right unit. The three return_* columns start NULL.
    If the table already allows RETURNING, only a missing return_* column is added (nothing is rebuilt).
    Safe to call on every start.
    """
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'ambulances'").fetchone()
    if row is None:
        return
    if "'RETURNING'" not in row[0]:
        old_columns = [r["name"] for r in conn.execute("PRAGMA table_info(ambulances)")]
        new_columns = [c for c in ("id", "unit_code", "status", "current_incident_id", "current_esi_level",
                                   "target_hospital_id", "lat", "lon") if c in old_columns]
        column_list = ", ".join(new_columns)
        with conn:
            conn.execute("ALTER TABLE ambulances RENAME TO ambulances_old")
            conn.execute(AMBULANCES_DDL)
            conn.execute(f"INSERT INTO ambulances ({column_list}) SELECT {column_list} FROM ambulances_old")
            conn.execute("DROP TABLE ambulances_old")
        return
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(ambulances)")}
    for name, sql_type in (("return_route_json", "TEXT"), ("return_started_at", "TIMESTAMP"),
                           ("return_eta_min", "REAL")):
        if name not in columns:
            with conn:
                conn.execute(f"ALTER TABLE ambulances ADD COLUMN {name} {sql_type} NULL")


def reset_database() -> None:
    """Delete ALL data (including the audit log) and rebuild a fresh simulation."""
    with closing(get_connection()) as conn:
        with conn:
            for table in TABLES:
                conn.execute(f"DROP TABLE IF EXISTS {table}")
    setup_database()


if __name__ == "__main__":
    setup_database()

    with closing(get_connection()) as conn:
        hospital_count = conn.execute("SELECT COUNT(*) FROM hospitals").fetchone()[0]
        ambulance_count = conn.execute("SELECT COUNT(*) FROM ambulances").fetchone()[0]

    print(f"Database file : {DB_PATH}")
    print(f"Hospitals     : {hospital_count}")
    print(f"Ambulances    : {ambulance_count}")
    print("SUCCESS: Vanguard Knights database is ready.")