"""
osrm_client.py - real road routing for Vanguard Knights (RoboCraft 2.0.0).

Every function calls a real OSRM HTTP server. There is no mock data and no
estimated fallback: if no server answers, an OSRMError is raised.

Endpoint order:
1. OSRM_URL from .env (default http://localhost:5000, local Docker OSRM)
2. http://router.project-osrm.org (public demo server)

Callers always pass (lat, lon). OSRM expects lon,lat; the swap happens here.
Times are car driving estimates WITHOUT live traffic.
Map data (c) OpenStreetMap contributors. Routing by OSRM.

Run from the project root:
    python backend\\osrm_client.py
"""

import json
import os
import time
from pathlib import Path
from threading import Lock

import requests
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

ROADS_FILE = PROJECT_ROOT / "data" / "osrm_roads.json"

LOCAL_OSRM_URL = (os.getenv("OSRM_URL") or "http://localhost:5000").rstrip("/")
PUBLIC_OSRM_URL = "http://router.project-osrm.org"

HEADERS = {"User-Agent": "VanguardKnights-EmergencyDispatch/1.0"}
CONNECT_TIMEOUT = 2   # seconds to open a connection
READ_TIMEOUT = 10     # seconds to wait for the answer

# After the first server fails, try the public one first for this long, so a
# machine without Docker does not pay the connect timeout on every call.
RETRY_PRIMARY_AFTER = 60
# The public server allows at most one request per second.
PUBLIC_MIN_INTERVAL = 1.0

_primary_failed_at = None
_last_public_request = 0.0
_last_endpoint = None
_public_lock = Lock()

# Finished road routes persisted to data/osrm_roads.json across restarts & resets.
# Key: (start_lat, start_lon, end_lat, end_lon) rounded to 4 decimals (~11 m).
_ROUTE_CACHE_MAX = 2048
_route_cache: dict[tuple, tuple[float, list[list[float]]]] = {}
_route_cache_lock = Lock()

Point = tuple[float, float]  # (lat, lon)


class OSRMError(RuntimeError):
    """Raised when no OSRM server can answer a request."""


def _key_to_str(key: tuple) -> str:
    return f"{key[0]:.4f},{key[1]:.4f}|{key[2]:.4f},{key[3]:.4f}"


def _str_to_key(raw: str) -> tuple | None:
    try:
        start_part, end_part = raw.split("|", 1)
        lat1, lon1 = start_part.split(",", 1)
        lat2, lon2 = end_part.split(",", 1)
        return (
            round(float(lat1), 4),
            round(float(lon1), 4),
            round(float(lat2), 4),
            round(float(lon2), 4),
        )
    except (ValueError, AttributeError):
        return None


def _save_roads_disk_locked() -> None:
    """Persist saved road segments atomically to data/osrm_roads.json."""
    try:
        ROADS_FILE.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            _key_to_str(k): {"eta": v[0], "geometry": v[1]}
            for k, v in _route_cache.items()
        }
        tmp_file = ROADS_FILE.with_suffix(".tmp")
        tmp_file.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp_file, ROADS_FILE)
    except OSError:
        pass


def _load_roads_disk() -> None:
    """Load saved road segments from data/osrm_roads.json on startup."""
    with _route_cache_lock:
        try:
            ROADS_FILE.parent.mkdir(parents=True, exist_ok=True)
            if not ROADS_FILE.exists():
                ROADS_FILE.write_text("{}", encoding="utf-8")
                return
            raw_data = json.loads(ROADS_FILE.read_text(encoding="utf-8"))
            if not isinstance(raw_data, dict):
                return
            for raw_key, entry in raw_data.items():
                if len(_route_cache) >= _ROUTE_CACHE_MAX:
                    break
                key = _str_to_key(raw_key)
                if (
                    key is not None
                    and isinstance(entry, dict)
                    and isinstance(entry.get("eta"), (int, float))
                    and isinstance(entry.get("geometry"), list)
                ):
                    _route_cache[key] = (
                        float(entry["eta"]),
                        [[float(p[0]), float(p[1])] for p in entry["geometry"] if len(p) >= 2],
                    )
        except (OSError, ValueError, TypeError):
            pass


_load_roads_disk()


def get_last_endpoint() -> str | None:
    """Base URL of the server that answered the most recent request.

    Useful for the audit log and the test output.
    """
    return _last_endpoint


def _format_points(points: list[Point]) -> str:
    """[(lat, lon), ...] -> 'lon,lat;lon,lat' as OSRM expects."""
    return ";".join(f"{lon},{lat}" for lat, lon in points)


def _endpoints() -> list[str]:
    """Servers to try, in order."""
    if LOCAL_OSRM_URL == PUBLIC_OSRM_URL:
        return [PUBLIC_OSRM_URL]
    recently_failed = (
        _primary_failed_at is not None
        and time.monotonic() - _primary_failed_at < RETRY_PRIMARY_AFTER
    )
    if recently_failed:
        return [PUBLIC_OSRM_URL, LOCAL_OSRM_URL]
    return [LOCAL_OSRM_URL, PUBLIC_OSRM_URL]


def _get(url: str, timeout: float | None = None) -> requests.Response:
    if timeout is None:
        return requests.get(url, headers=HEADERS, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
    return requests.get(url, headers=HEADERS, timeout=(min(CONNECT_TIMEOUT, timeout), timeout))


def _send(base_url: str, path: str, timeout: float | None = None) -> dict:
    """Send one request to one server and return OSRM's JSON answer."""
    global _last_public_request

    if base_url == PUBLIC_OSRM_URL:
        with _public_lock:  # FastAPI may call this from several threads
            wait = PUBLIC_MIN_INTERVAL - (time.monotonic() - _last_public_request)
            if wait > 0:
                time.sleep(wait)
            try:
                response = _get(base_url + path, timeout)
            finally:
                _last_public_request = time.monotonic()
    else:
        response = _get(base_url + path, timeout)

    try:
        data = response.json()
    except ValueError:
        raise OSRMError(f"HTTP {response.status_code}, reply was not JSON") from None

    # OSRM reports its own errors (NoRoute, TooBig, ...) in the "code" field.
    if not isinstance(data, dict) or data.get("code") != "Ok":
        detail = data if not isinstance(data, dict) else (
            f"{data.get('code')}: {data.get('message', 'no details')}"
        )
        raise OSRMError(f"HTTP {response.status_code}, {detail}")
    return data


def _request(path: str, timeout: float | None = None) -> dict:
    """Try each server in turn. Raise OSRMError only if all of them fail.

    timeout (seconds) caps the wait for each answer; None keeps the default.
    """
    global _primary_failed_at, _last_endpoint

    errors = []
    for base_url in _endpoints():
        try:
            data = _send(base_url, path, timeout)
        except (requests.RequestException, OSRMError) as exc:
            errors.append(f"  - {base_url}: {type(exc).__name__}: {exc}")
            if base_url == LOCAL_OSRM_URL:
                _primary_failed_at = time.monotonic()
            continue

        if base_url == LOCAL_OSRM_URL:
            _primary_failed_at = None
        _last_endpoint = base_url
        return data

    raise OSRMError(
        "Routing failed on every OSRM server. Check your internet connection "
        "or start the local OSRM container.\n" + "\n".join(errors)
    )


def _route_key(lat1: float, lon1: float, lat2: float, lon2: float) -> tuple:
    return (round(lat1, 4), round(lon1, 4), round(lat2, 4), round(lon2, 4))


def _cache_get(key: tuple):
    with _route_cache_lock:
        hit = _route_cache.get(key)
    return None if hit is None else (hit[0], [list(p) for p in hit[1]])


def _cache_put(key: tuple, eta: float, geometry: list[list[float]]) -> None:
    with _route_cache_lock:
        if key not in _route_cache and len(_route_cache) >= _ROUTE_CACHE_MAX:
            _route_cache.pop(next(iter(_route_cache)))   # oldest entry out
        _route_cache[key] = (eta, [list(p) for p in geometry])
        _save_roads_disk_locked()


def clear_route_cache(delete_disk: bool = False) -> None:
    with _route_cache_lock:
        _route_cache.clear()
        if delete_disk:
            _save_roads_disk_locked()


def get_route(
    lat1: float, lon1: float, lat2: float, lon2: float, timeout: float | None = None
) -> tuple[float, list[list[float]]]:
    """(minutes, road path [[lat, lon], ...]) from ONE request, cached by rounded coordinates.

    Failures are never cached. timeout (seconds) caps each server attempt.
    """
    key = _route_key(lat1, lon1, lat2, lon2)
    hit = _cache_get(key)
    if hit is not None:
        return hit
    points = _format_points([(lat1, lon1), (lat2, lon2)])
    data = _request(f"/route/v1/driving/{points}?overview=full&geometries=geojson", timeout)
    route = data["routes"][0]
    eta = round(route["duration"] / 60, 1)  # OSRM gives seconds
    # GeoJSON is [lon, lat]; Leaflet wants [lat, lon].
    geometry = [[lat, lon] for lon, lat in route["geometry"]["coordinates"]]
    _cache_put(key, eta, geometry)
    return eta, geometry


def get_travel_time_minutes(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Driving time in minutes (1 decimal) from point 1 to point 2."""
    hit = _cache_get(_route_key(lat1, lon1, lat2, lon2))
    if hit is not None:
        return hit[0]
    points = _format_points([(lat1, lon1), (lat2, lon2)])
    data = _request(f"/route/v1/driving/{points}?overview=false")
    return round(data["routes"][0]["duration"] / 60, 1)  # OSRM gives seconds


def get_route_geometry(lat1: float, lon1: float, lat2: float, lon2: float) -> list[list[float]]:
    """Road path as [[lat, lon], ...], ready for a Leaflet polyline (cached)."""
    return get_route(lat1, lon1, lat2, lon2)[1]


def get_duration_matrix_minutes(
    origins: list[tuple[float, float]],
    destinations: list[tuple[float, float]],
) -> list[list[float]]:
    """Travel times in minutes from every origin to every destination.

    One HTTP request. result[i][j] is the time from origins[i] to
    destinations[j]. An unreachable pair is float("inf"), so it is never
    picked as the nearest. Replace inf with None before returning it as JSON.
    """
    if not origins or not destinations:
        return [[] for _ in origins]

    # OSRM takes one list of points, then the positions of sources and targets.
    points = _format_points(list(origins) + list(destinations))
    sources = ";".join(str(i) for i in range(len(origins)))
    targets = ";".join(str(len(origins) + j) for j in range(len(destinations)))

    data = _request(
        f"/table/v1/driving/{points}"
        f"?sources={sources}&destinations={targets}&annotations=duration"
    )
    return [
        [float("inf") if seconds is None else round(seconds / 60, 1) for seconds in row]
        for row in data["durations"]
    ]


if __name__ == "__main__":
    # Coordinates copied from the seed data in database.py
    amb_01 = (-1.2841, 36.8233)
    amb_02 = (-1.2990, 36.8120)
    kenyatta = (-1.30111, 36.80722)
    mama_lucy = (-1.27378, 36.89900)

    print(f"Primary OSRM  : {LOCAL_OSRM_URL}")
    print(f"Fallback OSRM : {PUBLIC_OSRM_URL}\n")

    try:
        eta = get_travel_time_minutes(*amb_01, *kenyatta)
        print("[1] Travel time: AMB-01 -> Kenyatta National Hospital")
        print(f"    Answered by : {get_last_endpoint()}")
        print(f"    ETA         : {eta} minutes\n")

        path = get_route_geometry(*amb_01, *kenyatta)
        print("[2] Route geometry")
        print(f"    Answered by : {get_last_endpoint()}")
        print(f"    Points      : {len(path)}")
        print(f"    First [lat, lon] : {path[0]}")
        print(f"    Last  [lat, lon] : {path[-1]}\n")

        started = time.perf_counter()
        matrix = get_duration_matrix_minutes([amb_01, amb_02], [kenyatta, mama_lucy])
        elapsed = time.perf_counter() - started
        print("[3] Duration matrix (2 ambulances x 2 hospitals, minutes)")
        print(f"    Answered by : {get_last_endpoint()}")
        print(f"    AMB-01      : {matrix[0]}")
        print(f"    AMB-02      : {matrix[1]}")
        print(f"    Took        : {elapsed:.2f} s (includes any rate-limit wait)\n")

        print(f"Roads file    : {ROADS_FILE} (exists={ROADS_FILE.exists()}, saved_routes={len(_route_cache)})")
        print("SUCCESS: OSRM client is working.")
    except OSRMError as error:
        print(f"FAILED: {error}")
        raise SystemExit(1)