"""
analytics.py - Time-series analytics for the post-crisis report (Vanguard Knights).

Pure functions: no database, no network, no extra packages. executor.generate_after_action_report()
passes in the rows it has already read, so the numbers here come from the SAME consistent snapshot as the
rest of the report. Nothing here writes anything, and data/osrm_roads.json is never touched.

What it builds (the "time_series" key of GET /api/report):
    points   one entry per time slot: incident volume, ESI 1-5 counts, average ETA, plans proposed.
    summary  critical ESI 1-2 share, overall average ETA (same rule as summary_metrics), slowest ETA, deferral rate.

Prank / non-medical calls (status FILTERED, no ESI level) are not medical cases: they are left out of every point and
of every rate below, and only counted apart as summary.filtered_incidents. They never appear as "unclassified" or DEFERRED.

How time slots are chosen (so a live demo and a long history both look right):
  1. "batch" mode: incidents saved within BURST_GAP_SECONDS of each other form ONE point. A Gemini batch
     (1-30 incidents) or a "+10 Random Incidents" burst is written in one transaction, so it always lands in
     one point, however many incidents it holds. Points are spaced evenly: this is a SEQUENCE of batches.
  2. If that would give more than MAX_POINTS points, "time" mode takes over: incidents are grouped into
     wall-clock buckets of the smallest "nice" width (1 min ... 1 day) that fits MAX_POINTS. Empty periods are
     skipped, so a quiet hour does not leave a hole in the chart.
  3. No incidents at all -> mode "empty" and no points (the frontend shows a friendly empty state).

Run the self-test (it never touches the database):   python backend\\analytics.py
"""

import json
import math
from datetime import datetime, timezone

BURST_GAP_SECONDS = 10          # incidents closer than this belong to the same burst / batch
MAX_POINTS = 24                 # more points than this are merged into wall-clock buckets
BUCKET_MINUTES = (1, 2, 5, 10, 15, 30, 60, 120, 360, 720, 1440)
LOW_DATA_POINTS = 3             # fewer points than this: the chart still draws, with a "low data" note
ESI_LEVELS = (1, 2, 3, 4, 5)
AUTO_PLAN_PREFIX = "AUTO-"      # plans written by the deferred queue: nobody proposed them, so they are not "plans"


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _parse_time(value):
    """SQLite 'YYYY-MM-DD HH:MM:SS' (UTC) or an ISO string -> aware UTC datetime. None if it cannot be read."""
    if not value:
        return None
    text = str(value).strip().replace(" ", "T").replace("Z", "+00:00")
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _eta_records(incidents: list[dict], plans: list[dict]) -> list[tuple]:
    """(incident_id, eta_minutes) for every unit still on the case it was dispatched to.

    Deliberately the same rule as executor.generate_after_action_report, so the overall average here is
    identical to summary_metrics.average_eta_minutes (a preempted unit is not counted for its abandoned case).
    """
    current = {i["id"]: i for i in incidents if i.get("status") in ("ASSIGNED", "COMPLETED")}
    records = []
    for plan in plans:
        if plan.get("status") != "APPROVED":
            continue
        try:
            data = json.loads(plan["plan_json"])
        except (TypeError, ValueError, KeyError):
            continue
        id_of = {inc.get("ref"): inc.get("incident_id") for inc in data.get("incidents", [])}
        for a in data.get("assignments", []):
            incident_id = id_of.get(a.get("incident_ref"))
            inc = current.get(incident_id)
            if inc is None or inc.get("assigned_ambulance_id") != a.get("ambulance_id"):
                continue
            eta = a.get("eta_to_incident_min")
            if eta is None:
                eta = (a.get("route_eta_min") or {}).get("to_incident")
            if _is_number(eta):
                records.append((incident_id, float(eta)))
    return records


def _cluster_bursts(events: list[tuple]) -> list[list[tuple]]:
    """events = [(datetime, incident), ...] sorted by time. A gap above BURST_GAP_SECONDS starts a new group."""
    groups: list[list[tuple]] = []
    for event in events:
        if groups and (event[0] - groups[-1][-1][0]).total_seconds() <= BURST_GAP_SECONDS:
            groups[-1].append(event)
        else:
            groups.append([event])
    return groups


def _bucket_by_width(events: list[tuple], minutes: int) -> list[list[tuple]]:
    width = minutes * 60
    buckets: dict[int, list[tuple]] = {}
    for event in events:
        buckets.setdefault(int(event[0].timestamp() // width), []).append(event)
    return [buckets[key] for key in sorted(buckets)]


def _group_events(events: list[tuple]):
    """-> (mode, bucket_minutes, groups, truncated_count)."""
    groups = _cluster_bursts(events)
    if len(groups) <= MAX_POINTS:
        return "batch", None, groups, 0
    chosen = BUCKET_MINUTES[-1]
    for minutes in BUCKET_MINUTES:
        if len(_bucket_by_width(events, minutes)) <= MAX_POINTS:
            chosen = minutes
            break
    groups = _bucket_by_width(events, chosen)
    truncated = max(0, len(groups) - MAX_POINTS)
    return "time", chosen, groups[truncated:], truncated      # a huge history keeps the most recent points


def _round1(value):
    return round(value, 1) if value is not None else None


def build_time_series(incidents: list[dict], plans: list[dict]) -> dict:
    """The "time_series" block of the report. Never raises for odd rows: unreadable timestamps are skipped."""
    filtered_incidents = sum(1 for inc in incidents if inc.get("status") == "FILTERED")
    incidents = [inc for inc in incidents if inc.get("status") != "FILTERED"]    # medical cases only from here on

    eta_of: dict[int, list[float]] = {}
    all_etas: list[float] = []
    for incident_id, eta in _eta_records(incidents, plans):
        eta_of.setdefault(incident_id, []).append(eta)
        all_etas.append(eta)

    events, undated = [], 0
    for inc in incidents:
        moment = _parse_time(inc.get("created_at"))
        if moment is None:
            undated += 1
        else:
            events.append((moment, inc))
    events.sort(key=lambda e: (e[0], e[1].get("id") or 0))

    mode, bucket_minutes, groups, truncated = ("empty", None, [], 0) if not events else _group_events(events)

    points = []
    for number, group in enumerate(groups, start=1):
        esi = {str(level): 0 for level in ESI_LEVELS}
        unclassified = assigned = deferred = 0
        etas: list[float] = []
        for _, inc in group:
            level = inc.get("esi_level")
            if level in ESI_LEVELS:
                esi[str(level)] += 1
            else:
                unclassified += 1
            assigned += inc.get("status") in ("ASSIGNED", "COMPLETED")
            deferred += inc.get("status") == "DEFERRED"
            etas.extend(eta_of.get(inc.get("id"), []))
        points.append({
            "index": number,
            "start": _iso(group[0][0]),
            "end": _iso(group[-1][0]),
            "incidents": len(group),
            "esi": esi,
            "unclassified": unclassified,
            "critical": esi["1"] + esi["2"],
            "assigned": assigned,
            "deferred": deferred,
            "plans": 0,
            "eta_avg": _round1(sum(etas) / len(etas)) if etas else None,
            "eta_max": _round1(max(etas)) if etas else None,
            "eta_n": len(etas),
        })

    # Plan activity: each proposed plan (AUTO- queue plans excluded) counts in the last point that started before it.
    plans_total = 0
    if points:
        starts = [_parse_time(p["start"]) for p in points]
        for plan in plans:
            if str(plan.get("plan_id", "")).startswith(AUTO_PLAN_PREFIX):
                continue
            moment = _parse_time(plan.get("created_at"))
            if moment is None:
                continue
            plans_total += 1
            slot = 0
            for position, start in enumerate(starts):
                if start <= moment:
                    slot = position
            points[slot]["plans"] += 1

    classified = sum(sum(inc.get("esi_level") == level for inc in incidents) for level in ESI_LEVELS)
    critical = sum(1 for inc in incidents if inc.get("esi_level") in (1, 2))
    deferred_now = sum(1 for inc in incidents if inc.get("status") == "DEFERRED")
    busiest = max(points, key=lambda p: p["incidents"])["index"] if points else None

    return {
        "mode": mode,                               # "batch" | "time" | "empty"
        "bucket_minutes": bucket_minutes,           # only in "time" mode
        "burst_gap_seconds": BURST_GAP_SECONDS,
        "max_points": MAX_POINTS,
        "low_data": len(points) < LOW_DATA_POINTS,
        "truncated_points": truncated,
        "undated_incidents": undated,
        "points": points,
        "summary": {
            "total_incidents": len(incidents),             # medical cases (filtered calls are counted apart)
            "filtered_incidents": filtered_incidents,
            "classified_incidents": classified,
            "critical_incidents": critical,
            "critical_share_pct": _round1(100 * critical / classified) if classified else None,
            "average_eta_minutes": _round1(sum(all_etas) / len(all_etas)) if all_etas else None,
            "eta_cases_counted": len(all_etas),
            "slowest_eta_minutes": _round1(max(all_etas)) if all_etas else None,
            "deferral_rate_pct": _round1(100 * deferred_now / len(incidents)) if incidents else None,
            "plans_proposed": plans_total,
            "busiest_point": busiest,
        },
    }


# --------------------------------------------------------------------------
# Self-test: synthetic rows only, the database is never opened.
# --------------------------------------------------------------------------

if __name__ == "__main__":
    from datetime import timedelta

    failures = []

    def check(label, condition):
        print(f"  [{'PASS' if condition else 'FAIL'}] {label}")
        if not condition:
            failures.append(label)

    base = datetime(2026, 12, 13, 10, 0, 0, tzinfo=timezone.utc)
    stamp = lambda moment: moment.strftime("%Y-%m-%d %H:%M:%S")      # the exact SQLite format

    def inc(i, when, esi, status="ASSIGNED", amb=1):
        return {"id": i, "created_at": stamp(when), "esi_level": esi, "status": status, "assigned_ambulance_id": amb}

    def plan(plan_id, when, assignments, incidents, status="APPROVED"):
        return {"plan_id": plan_id, "status": status, "created_at": stamp(when),
                "plan_json": json.dumps({"incidents": incidents, "assignments": assignments})}

    print("[1] empty database")
    empty = build_time_series([], [])
    check("mode is empty, no points", empty["mode"] == "empty" and empty["points"] == [] and empty["low_data"])
    check("summary values are None, not crashes", empty["summary"]["average_eta_minutes"] is None
          and empty["summary"]["critical_share_pct"] is None)

    print("[2] two rapid bursts of 10 and 5 incidents (same second inside a batch)")
    rows = [inc(i, base, 1 + i % 5) for i in range(1, 11)] + [inc(i, base + timedelta(minutes=3), 2) for i in range(11, 16)]
    rows[0]["status"] = "DEFERRED"
    refs = [{"ref": f"INC-{i:02d}", "incident_id": i} for i in range(1, 16)]
    asg = [{"incident_ref": "INC-02", "ambulance_id": 1, "eta_to_incident_min": 4.0},
           {"incident_ref": "INC-03", "ambulance_id": 1, "route_eta_min": {"to_incident": 8.0}},
           {"incident_ref": "INC-12", "ambulance_id": 1, "eta_to_incident_min": 6.0}]
    plans = [plan("PLAN-A", base, asg[:2], refs), plan("PLAN-B", base + timedelta(minutes=3), asg[2:], refs),
             plan("AUTO-1A2B3C", base + timedelta(minutes=9), [], refs)]
    ts = build_time_series(rows, plans)
    check("batch mode, 2 points", ts["mode"] == "batch" and len(ts["points"]) == 2)
    check("burst sizes 10 and 5", [p["incidents"] for p in ts["points"]] == [10, 5])
    check("ESI counts add up per point", all(sum(p["esi"].values()) + p["unclassified"] == p["incidents"] for p in ts["points"]))
    check("average ETA per point (4 and 8 -> 6.0, then 6.0)", [p["eta_avg"] for p in ts["points"]] == [6.0, 6.0])
    check("overall average ETA = (4+8+6)/3 = 6.0", ts["summary"]["average_eta_minutes"] == 6.0 and ts["summary"]["eta_cases_counted"] == 3)
    check("AUTO plan is not counted as a proposed plan", ts["summary"]["plans_proposed"] == 2 and [p["plans"] for p in ts["points"]] == [1, 1])
    check("critical share = ESI 1-2 / classified", ts["summary"]["critical_share_pct"] == round(100 * ts["summary"]["critical_incidents"] / 15, 1))
    check("deferral rate = 1 / 15", ts["summary"]["deferral_rate_pct"] == 6.7)
    check("low_data flag set for 2 points", ts["low_data"] is True)

    print("[3] a unit that was preempted is not counted for its abandoned case")
    moved = [dict(r) for r in rows]
    moved[1]["assigned_ambulance_id"] = 99
    check("ETA of the abandoned case dropped", build_time_series(moved, plans)["summary"]["eta_cases_counted"] == 2)

    print("[4] 40 spaced incidents (every 90 s) fall back to wall-clock buckets")
    spaced = [inc(i, base + timedelta(seconds=90 * i), 1 + i % 5) for i in range(40)]
    ts = build_time_series(spaced, [])
    check("time mode with at most MAX_POINTS points", ts["mode"] == "time" and 0 < len(ts["points"]) <= MAX_POINTS)
    check("no incident lost", sum(p["incidents"] for p in ts["points"]) == 40)
    check("bucket width reported", ts["bucket_minutes"] in BUCKET_MINUTES)

    print("[5] odd rows never crash")
    odd = build_time_series([{"id": 1, "created_at": "not a date", "esi_level": None, "status": "PENDING"},
                             {"id": 2, "created_at": None, "esi_level": 3, "status": "PENDING"},
                             inc(3, base, None, "PENDING")],
                            [{"plan_id": "X", "status": "APPROVED", "created_at": "bad", "plan_json": "{broken"}])
    check("undated incidents counted aside", odd["undated_incidents"] == 2 and len(odd["points"]) == 1)
    check("unclassified incident shown as such", odd["points"][0]["unclassified"] == 1)

    print("[6] filtered prank calls are kept apart")
    prank_row = {"id": 99, "created_at": stamp(base), "esi_level": None, "status": "FILTERED", "assigned_ambulance_id": None}
    with_prank = build_time_series(rows + [prank_row], plans)
    plain = build_time_series(rows, plans)
    check("filtered call is counted apart", with_prank["summary"]["filtered_incidents"] == 1 and plain["summary"]["filtered_incidents"] == 0)
    check("it changes no point, rate or total", with_prank["points"] == plain["points"]
          and with_prank["summary"]["total_incidents"] == 15 and with_prank["summary"]["deferral_rate_pct"] == 6.7
          and sum(p["unclassified"] for p in with_prank["points"]) == 0)

    print("\n" + ("ALL CHECKS PASSED" if not failures else f"{len(failures)} CHECK(S) FAILED"))
    raise SystemExit(1 if failures else 0)
