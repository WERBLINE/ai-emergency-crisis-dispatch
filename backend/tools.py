"""
tools.py - the "hands" of the Vanguard Knights AI agent (RoboCraft 2.0.0).

The LangGraph agent decides WHAT to do; these five functions do it by reading
the real SQLite database and calling the real OSRM routing server.
There is no hardcoded or mock data in this file.

Reading tools   : fetch_available_ambulances, fetch_busy_preemptable_ambulances,
                  fetch_hospitals, live_position
Routing tools   : compute_travel_matrix, fetch_single_route

Every value returned is JSON-safe (no inf / NaN), so FastAPI can send it as is.

Run from the project root:
    python backend\\tools.py
"""

import json
import math
import threading
import time
from contextlib import closing
from datetime import datetime, timezone

# Works in all three ways this file can be started:
#   python backend\tools.py            -> run directly as a script
#   from backend.tools import ...      -> imported as part of a package
#   import tools (backend/ on sys.path) -> how main.py imports its siblings
try:
    from . import database, osrm_client  # package import
except ImportError:
    import database  # script import: backend/ is already on sys.path
    import osrm_client

# Preemption rule from the project spec: a unit serving an ESI 4 or ESI 5
# (minor) patient may be diverted when a critical ESI 1 case arrives.
PREEMPTABLE_MIN_ESI = 4

# Units a new plan may send out. A RETURNING unit (driving home after a hand-over, nothing queued) is exactly as
# eligible as an AVAILABLE one: it is never treated as BUSY and never causes a false deferral.
DISPATCHABLE_STATUSES = ("AVAILABLE", "RETURNING")
FALLBACK_SPEED_M_PER_MIN = 500   # ~30 km/h; only used when a return leg has no stored ETA


# --------------------------------------------------------------------------
# Simulation speed
# --------------------------------------------------------------------------
# The dashboard plays the simulation at 1x, 6x ... Every unit's drive home (RETURNING) is timed by the SERVER, so the
# server has to know that speed: a return leg that is `eta` simulated minutes long takes eta / speed real minutes.
#
# The speed can change while a unit is on the road, so it is kept as a history of (effective-from, multiplier) pairs and
# the simulated time a leg has used is the INTEGRAL of the speed since the leg started. A speed change therefore never
# moves a unit: only the pace changes from that moment on. With no change ever made (speed 1.0) the integral is exactly
# the wall-clock time, so everything behaves as before.
#
# Change times are floored to a whole second, the resolution of return_started_at (SQLite CURRENT_TIMESTAMP): a leg that
# starts in the same second after a change gets the new speed for its whole length.

SIM_SPEED_DEFAULT = 1.0
SIM_SPEED_MIN = 0.5
SIM_SPEED_MAX = 20.0
_SPEED_HISTORY_LIMIT = 1000            # a leg never needs more than the recent changes
_speed_lock = threading.Lock()
_speed_changes: list[tuple[float, float]] = [(0.0, SIM_SPEED_DEFAULT)]   # (epoch seconds, multiplier), oldest first


def clamp_sim_speed(speed) -> float:
    """The speed as a float inside [SIM_SPEED_MIN, SIM_SPEED_MAX]. Raises ValueError for NaN / inf / non-numbers."""
    try:
        value = float(speed)
    except (TypeError, ValueError) as error:
        raise ValueError(f"simulation speed must be a number, not {speed!r}") from error
    if not math.isfinite(value):
        raise ValueError(f"simulation speed must be a finite number, not {speed!r}")
    return min(max(value, SIM_SPEED_MIN), SIM_SPEED_MAX)


def get_sim_speed() -> float:
    """The active simulation speed multiplier (1.0 by default)."""
    with _speed_lock:
        return _speed_changes[-1][1]


def set_sim_speed(speed, now_ts: float | None = None) -> float:
    """Sets the simulation speed (clamped to 0.5 .. 20.0) from now on and returns the value that is active."""
    value = clamp_sim_speed(speed)
    at = float(math.floor(time.time() if now_ts is None else now_ts))
    with _speed_lock:
        if _speed_changes[-1][1] == value:
            return value
        if _speed_changes[-1][0] >= at and len(_speed_changes) > 1:
            _speed_changes[-1] = (_speed_changes[-1][0], value)       # two changes inside one second: the last one wins
        else:
            _speed_changes.append((max(at, _speed_changes[-1][0]), value))
        if len(_speed_changes) > _SPEED_HISTORY_LIMIT:
            del _speed_changes[1]
        return value


def sim_elapsed_seconds(started: datetime, now: datetime) -> float:
    """Simulated seconds between two moments: the integral of the speed over [started, now] (0 when now <= started)."""
    t0, t1 = started.timestamp(), now.timestamp()
    if t1 <= t0:
        return 0.0
    with _speed_lock:
        changes = list(_speed_changes)
    total = 0.0
    for i, (since, speed) in enumerate(changes):
        until = changes[i + 1][0] if i + 1 < len(changes) else math.inf
        lo, hi = max(since, t0), min(until, t1)
        if hi > lo:
            total += (hi - lo) * speed
    return total


def _clean_float(val):
    """Return val as a float, or None if it is missing, inf, -inf or NaN.

    JSON has no inf/NaN. OSRM returns "no route" as inf in our client, and
    sending it to FastAPI would crash or produce invalid JSON.
    """
    if val is None:
        return None
    try:
        number = float(val)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _query(sql: str, params: tuple = ()) -> list[dict]:
    """Run a read-only SELECT and return every row as a plain dict."""
    with closing(database.get_connection()) as conn:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]


# --------------------------------------------------------------------------
# Reading tools (SQLite)
# --------------------------------------------------------------------------

def _metres_between(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Flat-earth distance in metres: exact enough inside one city."""
    k = math.cos(math.radians((lat1 + lat2) / 2))
    return math.hypot((lat2 - lat1) * 110574, (lon2 - lon1) * 111320 * k)


def _parse_utc(text) -> datetime | None:
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def live_position(unit: dict, now: datetime | None = None) -> dict:
    """Where a unit is RIGHT NOW, as {lat, lon, returning, progress, eta_remaining_min, route}.

    A RETURNING unit is interpolated along its stored return leg (return_route_json: hospital -> base) by the SIMULATED
    time elapsed since return_started_at (real time x the active sim speed, see set_sim_speed), against return_eta_min
    (estimated from the path length at 30 km/h when no ETA is stored). progress is 0..1; at 1 the unit stands on its
    base. eta_remaining_min is REAL minutes left at the current speed (a 6-min leg at 6x: 1.0 at the start). Any other unit is at (lat, lon), its base
    (the map animates BUSY units itself), and progress / eta_remaining_min / route are None.
    `unit` is an ambulances row (dict or sqlite3.Row). Never raises on a damaged return leg: it falls back to the base.
    """
    base = (unit["lat"], unit["lon"])
    plain = {"lat": base[0], "lon": base[1], "returning": False, "progress": None,
             "eta_remaining_min": None, "route": None}
    if unit["status"] != "RETURNING":
        return plain
    try:
        route = [(float(p[0]), float(p[1])) for p in json.loads(unit["return_route_json"] or "[]")]
    except (TypeError, ValueError, IndexError):
        route = []
    if len(route) < 2:
        return {**plain, "returning": True, "progress": 1.0, "eta_remaining_min": 0.0, "route": []}

    lengths = [_metres_between(*route[i], *route[i + 1]) for i in range(len(route) - 1)]
    total = sum(lengths)
    eta = _clean_float(unit["return_eta_min"])
    if eta is None or eta <= 0:
        eta = total / FALLBACK_SPEED_M_PER_MIN
    started = _parse_utc(unit["return_started_at"])
    now = now or datetime.now(timezone.utc)
    # eta is the leg's length in SIMULATED minutes; the time it has used is simulated too (speed-scaled, see above).
    elapsed_min = sim_elapsed_seconds(started, now) / 60 if started else 0.0
    speed = get_sim_speed()
    progress = 1.0 if eta <= 0 else min(elapsed_min / eta, 1.0)

    if progress >= 1.0 or total <= 0:
        lat, lon = route[-1]
    else:
        target, lat, lon = progress * total, route[0][0], route[0][1]
        for i, seg in enumerate(lengths):
            if target <= seg or i == len(lengths) - 1:
                t = 0.0 if seg <= 0 else min(target / seg, 1.0)
                lat = route[i][0] + (route[i + 1][0] - route[i][0]) * t
                lon = route[i][1] + (route[i + 1][1] - route[i][1]) * t
                break
            target -= seg
    # The remaining ETA is what is left of the leg at the CURRENT pace: simulated minutes left / speed = real minutes left.
    return {"lat": lat, "lon": lon, "returning": True, "progress": round(progress, 4),
            "eta_remaining_min": round(max(eta - elapsed_min, 0.0) / speed, 3), "route": [list(p) for p in route],
            "sim_speed": speed}


def fetch_available_ambulances() -> list[dict]:
    """Every ambulance a new plan may dispatch: status 'AVAILABLE' or 'RETURNING'.

    A RETURNING unit is still on the road home but is 100% eligible: it is in the same pool as an idle unit, so it
    is never skipped as BUSY and never the reason a case is deferred. Its "lat"/"lon" are its LIVE position (the
    point on its return leg it has reached now), so the planner's ETA and the dispatch route start where the unit
    really is. Every row also has "base_lat"/"base_lon" (the permanent base), "is_returning" and, for a
    RETURNING unit, "return_progress" and "return_eta_remaining_min". The raw return_route_json is left out.
    """
    marks = ",".join("?" * len(DISPATCHABLE_STATUSES))
    rows = _query(f"SELECT * FROM ambulances WHERE status IN ({marks}) ORDER BY unit_code", DISPATCHABLE_STATUSES)
    now = datetime.now(timezone.utc)
    for row in rows:
        row["base_lat"], row["base_lon"] = row["lat"], row["lon"]
        pos = live_position(row, now)
        row["is_returning"] = pos["returning"]
        row["return_progress"] = pos["progress"]
        row["return_eta_remaining_min"] = pos["eta_remaining_min"]
        row["lat"], row["lon"] = pos["lat"], pos["lon"]
        row.pop("return_route_json", None)
    return rows


def fetch_busy_preemptable_ambulances() -> list[dict]:
    """BUSY ambulances serving ESI 4-5 patients (a RETURNING unit serves no patient: it is in the free pool instead).

    If a sudden ESI 1 emergency arrives and no unit is free, the agent may
    divert one of these. A busy unit with an unknown (NULL) severity is NOT
    included: the agent must never divert a patient it knows nothing about.
    """
    return _query(
        "SELECT * FROM ambulances "
        "WHERE status = 'BUSY' AND current_esi_level >= ? "
        "ORDER BY current_esi_level DESC, unit_code",
        (PREEMPTABLE_MIN_ESI,),
    )


def fetch_hospitals() -> list[dict]:
    """All hospitals, including has_icu and icu_beds_available."""
    return _query("SELECT * FROM hospitals ORDER BY id")


# --------------------------------------------------------------------------
# Routing tools (real OSRM calls)
# --------------------------------------------------------------------------

def compute_travel_matrix(
    origins: list[tuple[float, float]],
    destinations: list[tuple[float, float]],
) -> list[list[float | None]]:
    """Driving minutes from every origin to every destination, in ONE request.

    Points are (lat, lon). result[i][j] is origins[i] -> destinations[j].
    A pair with no road route is None. Raises osrm_client.OSRMError if no
    OSRM server answers (the caller decides how to react; nothing is faked).
    """
    matrix = osrm_client.get_duration_matrix_minutes(origins, destinations)
    return [[_clean_float(cell) for cell in row] for row in matrix]


def fetch_single_route(lat1: float, lon1: float, lat2: float, lon2: float) -> dict:
    """ETA and road path for ONE trip, for the map.

    Call this only for units that were actually dispatched: each call is two
    OSRM requests, and the public server allows about one request per second.
    geometry is [[lat, lon], ...], ready for a Leaflet polyline.
    """
    eta = osrm_client.get_travel_time_minutes(lat1, lon1, lat2, lon2)
    geometry = osrm_client.get_route_geometry(lat1, lon1, lat2, lon2)
    return {"eta_minutes": _clean_float(eta), "geometry": geometry}


# --------------------------------------------------------------------------
# Verification: python backend\tools.py
# --------------------------------------------------------------------------

if __name__ == "__main__":
    database.setup_database()  # make sure the tables exist and are seeded

    ambulances = fetch_available_ambulances()
    preemptable = fetch_busy_preemptable_ambulances()
    hospitals = fetch_hospitals()

    print(f"Database file           : {database.DB_PATH}")
    print(f"Available ambulances    : {len(ambulances)}  (AVAILABLE + RETURNING)")
    print(f"Preemptable (busy ESI>=4): {len(preemptable)}")
    print(f"Hospitals               : {len(hospitals)}")

    if len(ambulances) < 2 or len(hospitals) < 2:
        print("FAILED: need at least 2 available ambulances and 2 hospitals "
              "for the matrix test. Run reset_database() and try again.")
        raise SystemExit(1)

    origins = [(a["lat"], a["lon"]) for a in ambulances[:2]]
    destinations = [(h["lat"], h["lon"]) for h in hospitals[:2]]

    print("\nTravel-time matrix (minutes, rows = ambulances, columns = hospitals):")
    try:
        matrix = compute_travel_matrix(origins, destinations)
    except osrm_client.OSRMError as error:
        print(f"FAILED: {error}")
        raise SystemExit(1)

    for amb, row in zip(ambulances[:2], matrix):
        cells = [f"{cell} min" if cell is not None else "no route" for cell in row]
        print(f"  {amb['unit_code']} -> "
              + " | ".join(f"{h['name']}: {c}" for h, c in zip(hospitals[:2], cells)))
    print(f"  Answered by: {osrm_client.get_last_endpoint()}")

    print("\nSUCCESS: Vanguard Knights tools are ready.")