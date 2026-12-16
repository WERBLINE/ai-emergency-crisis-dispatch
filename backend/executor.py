"""
executor.py - the write side of Vanguard Knights (RoboCraft 2.0.0).

The AI agent only PROPOSES. Nothing about ambulances or ICU beds changes
until a human approves, and every step is written to the audit log.

    save_proposed_plan(plan_id, plan_data)      -> stores a plan, changes NO unit
    execute_dispatch_plan(plan_id, decision)    -> human APPROVED / REJECTED
    attach_route_geometries(plan_id)            -> road paths for the map
    complete_handover(ambulance_id)             -> hospital hand-over: next deferred case (BUSY) or RETURNING
    complete_return(ambulance_id)               -> a RETURNING unit reached its base: AVAILABLE
    report_return_position(ambulance_id, lat, lon) / tick_returning_units()  -> detect arrival at the base
    generate_after_action_report()              -> metrics + audit trail

plan_data format (the agent must produce exactly this):

    {
      "incidents": [        # NEW reports in this batch
        {"ref": "R01", "raw_text": "...", "esi_level": 1, "requires_icu": 1,
         "lat": -1.30, "lon": 36.81}
      ],
      "assignments": [      # dispatch one unit to one incident
        {"incident_ref": "R01", "ambulance_id": 3, "hospital_id": 1,
         "eta_to_incident_min": 4.2}                      # eta is optional
      ],
      "deferrals": [        # MEDICAL incidents that must wait, with a written reason
        {"incident_ref": "R02", "reason": "All units are on higher-acuity cases"}
      ],
      "filtered_calls": [   # prank / non-medical calls: rejected, never deferred, no ESI level
        {"incident_ref": "R03", "reason": "Filtered as non-medical / prank call ..."}
      ],                    # such an incident has "is_prank_or_non_medical": true and "esi_level": null
      "preemptions": [      # units pulled off a minor case (ESI 4-5) for an ESI 1 (ESI 5 is a normal, dispatchable case)
        {"ambulance_id": 5, "incident_id": 17, "reason": "optional text"}
      ]
    }

Every incident in "incidents" must appear exactly once in "assignments", "deferrals"
or (prank / non-medical calls only) "filtered_calls". A filtered call is saved with status FILTERED and no ESI
level, and logged as INCIDENT_FILTERED, so it is never counted as DEFERRED. A preempted unit must be reassigned, in the same plan, to the
higher-acuity incident that diverts it (ESI 1, or ESI 2 under the newer tools.PREEMPT_RULES). After saving, each incident also carries its database
"incident_id" (and so do its assignment / deferral).

Run from the project root:
    python backend\\executor.py
"""

import copy
import json
import logging
import math
import secrets
import sys
from contextlib import closing, contextmanager
from datetime import datetime, timezone

# Works as a script, as `backend.executor`, and with backend/ on sys.path.
try:
    from . import analytics, database, osrm_client, tools
except ImportError:
    import analytics
    import database
    import osrm_client
    import tools

log = logging.getLogger("uvicorn.error")

WAITING = "WAITING_FOR_APPROVAL"
APPROVED = "APPROVED"
REJECTED = "REJECTED"

AVAILABLE = "AVAILABLE"
BUSY = "BUSY"
RETURNING = "RETURNING"
# Units that a plan may send out: a RETURNING unit is still on the road and can be re-dispatched at once.
DISPATCHABLE = (AVAILABLE, RETURNING)

AUTO_PLAN_PREFIX = "AUTO-"   # plans written by the deferred queue itself, never proposed to or approved by a human
AT_BASE_METRES = 30          # a hospital this close to the unit's base needs no return trip / counts as "arrived"
FALLBACK_SPEED_M_PER_MIN = 500   # ~30 km/h, only used to estimate a straight-line return when OSRM is down

# Clears the return-leg tracking whenever a unit leaves the RETURNING state (re-dispatched, preempted, arrived).
_CLEAR_RETURN_SQL = "return_route_json = NULL, return_started_at = NULL, return_eta_min = NULL"

PREEMPTABLE_MIN_ESI = tools.PREEMPTABLE_MIN_ESI  # only ESI 4-5 units can be diverted
PREEMPTING_ESI = 1                                # ...and only for an ESI 1 emergency
DEFAULT_PREEMPT_REASON = "Preempted by sudden critical ESI 1 emergency"


def _preemptable_levels(esi):
    """ESI levels a case of this level may divert a unit from (tools.PREEMPT_RULES, the agent's table).
    An older tools.py without it only knows the original rule: ESI 1 may divert ESI 4-5."""
    rule = getattr(tools, "preemptable_levels", None)
    if callable(rule):
        return tuple(rule(esi))
    return tuple(range(PREEMPTABLE_MIN_ESI, 6)) if esi == PREEMPTING_ESI else ()


class PlanValidationError(ValueError):
    """The plan is malformed, breaks a safety rule, or no longer matches reality."""


class HandoverError(ValueError):
    """A hand-over / return call cannot be applied. status_code is the HTTP code the API layer should answer
    (404 unknown unit, 409 the unit is doing something else); nothing was changed."""

    def __init__(self, message, status_code=409):
        super().__init__(message)
        self.status_code = status_code


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

@contextmanager
def _transaction():
    """One all-or-nothing write transaction.

    BEGIN IMMEDIATE takes the write lock at the start, so two operators
    approving the same plan at the same moment cannot both succeed.
    """
    with closing(database.get_connection()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def _log(conn, plan_id, action_type, details):
    """Append one line to the audit trail (inside the caller's transaction)."""
    conn.execute(
        "INSERT INTO audit_logs (plan_id, action_type, details) VALUES (?, ?, ?)",
        (plan_id, action_type, details),
    )


def record_event(plan_id, action_type, details):
    """Write one audit line in its own transaction (for callers outside this module)."""
    with _transaction() as conn:
        _log(conn, plan_id, action_type, details)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _finite_or_none(value):
    return float(value) if _is_number(value) else None


# --------------------------------------------------------------------------
# Validation (the last safety net between the agent and the database)
# --------------------------------------------------------------------------

def _validate_structure(plan_data):
    """Check the shape of plan_data. Returns {incident ref: incident dict}."""
    if not isinstance(plan_data, dict):
        raise PlanValidationError("plan_data must be a dict")
    for key in ("incidents", "assignments", "deferrals", "filtered_calls", "preemptions"):
        value = plan_data.get(key, [])
        if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
            raise PlanValidationError(f"plan_data['{key}'] must be a list of dicts")
    if not plan_data.get("incidents"):
        raise PlanValidationError("plan_data['incidents'] is empty: there is nothing to plan")

    by_ref = {}
    for inc in plan_data["incidents"]:
        ref = inc.get("ref")
        if not isinstance(ref, str) or not ref.strip():
            raise PlanValidationError("every incident needs a non-empty string 'ref'")
        if ref in by_ref:
            raise PlanValidationError(f"incident ref '{ref}' is used twice")
        if not isinstance(inc.get("raw_text"), str) or not inc["raw_text"].strip():
            raise PlanValidationError(f"incident '{ref}': raw_text is missing")
        if inc.get("is_prank_or_non_medical"):
            # Not a medical case: no clinical level (never "ESI 5") and no ICU.
            if inc.get("esi_level") is not None:
                raise PlanValidationError(f"incident '{ref}': a prank / non-medical call has no ESI level (esi_level must be null)")
            if inc.get("requires_icu") not in (False, 0, None):
                raise PlanValidationError(f"incident '{ref}': a prank / non-medical call cannot need an ICU")
            inc["requires_icu"] = False
        else:
            if not _is_int(inc.get("esi_level")) or not 1 <= inc["esi_level"] <= 5:
                raise PlanValidationError(f"incident '{ref}': esi_level must be an integer 1-5")
            if not _is_int(inc.get("requires_icu")) and not isinstance(inc.get("requires_icu"), bool):
                raise PlanValidationError(f"incident '{ref}': requires_icu must be true/false or 0/1")
            if int(inc["requires_icu"]) not in (0, 1):
                raise PlanValidationError(f"incident '{ref}': requires_icu must be true/false or 0/1")
        if not (_is_number(inc.get("lat")) and -90 <= inc["lat"] <= 90
                and _is_number(inc.get("lon")) and -180 <= inc["lon"] <= 180):
            raise PlanValidationError(f"incident '{ref}': lat/lon must be valid numbers")
        if inc.get("incident_id") is not None and not _is_int(inc["incident_id"]):
            raise PlanValidationError(f"incident '{ref}': incident_id must be an integer")
        by_ref[ref] = inc

    handled, ambulances_used = set(), set()
    for a in plan_data.get("assignments", []):
        ref = a.get("incident_ref")
        if ref not in by_ref:
            raise PlanValidationError(f"assignment points to unknown incident_ref {ref!r}")
        if by_ref[ref].get("is_prank_or_non_medical"):
            raise PlanValidationError(f"incident '{ref}' is a prank / non-medical call: it can never get an ambulance")
        if ref in handled:
            raise PlanValidationError(f"incident '{ref}' is handled more than once")
        if not _is_int(a.get("ambulance_id")) or not _is_int(a.get("hospital_id")):
            raise PlanValidationError(f"assignment for '{ref}' needs integer ambulance_id and hospital_id")
        if a["ambulance_id"] in ambulances_used:
            raise PlanValidationError(f"ambulance {a['ambulance_id']} is assigned twice")
        if a.get("eta_to_incident_min") is not None and not _is_number(a["eta_to_incident_min"]):
            raise PlanValidationError(f"assignment for '{ref}': eta_to_incident_min must be a finite number or null")
        handled.add(ref)
        ambulances_used.add(a["ambulance_id"])

    for d in plan_data.get("deferrals", []):
        ref = d.get("incident_ref")
        if ref not in by_ref:
            raise PlanValidationError(f"deferral points to unknown incident_ref {ref!r}")
        if by_ref[ref].get("is_prank_or_non_medical"):
            raise PlanValidationError(f"incident '{ref}' is a prank / non-medical call: it is filtered, never deferred")
        if ref in handled:
            raise PlanValidationError(f"incident '{ref}' is handled more than once")
        if not isinstance(d.get("reason"), str) or not d["reason"].strip():
            raise PlanValidationError(f"deferral of '{ref}' needs a written reason")
        handled.add(ref)

    for f in plan_data.get("filtered_calls", []):
        ref = f.get("incident_ref")
        if ref not in by_ref:
            raise PlanValidationError(f"filtered call points to unknown incident_ref {ref!r}")
        if not by_ref[ref].get("is_prank_or_non_medical"):
            raise PlanValidationError(f"incident '{ref}' is a medical case: it cannot be filtered as a prank")
        if ref in handled:
            raise PlanValidationError(f"incident '{ref}' is handled more than once")
        if not isinstance(f.get("reason"), str) or not f["reason"].strip():
            raise PlanValidationError(f"filtered call '{ref}' needs a written reason")
        handled.add(ref)

    missing = [ref for ref in by_ref if ref not in handled]
    if missing:
        raise PlanValidationError(f"incidents with no assignment, deferral or filter decision: {missing}")

    preempted = set()
    for p in plan_data.get("preemptions", []):
        if not _is_int(p.get("ambulance_id")) or not _is_int(p.get("incident_id")):
            raise PlanValidationError("a preemption needs integer ambulance_id and incident_id")
        if p["ambulance_id"] in preempted:
            raise PlanValidationError(f"ambulance {p['ambulance_id']} is preempted twice")
        preempted.add(p["ambulance_id"])

    try:
        json.dumps(plan_data, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise PlanValidationError(f"plan_data must be plain JSON with no inf/NaN: {exc}") from None
    return by_ref


def _check_against_database(conn, plan_data, by_ref, *, saved):
    """Check the plan against the CURRENT database state.

    saved=False: plan is new (its incidents are not in the database yet).
    saved=True : plan is being approved; incidents must still be PENDING, and
                 the database values (not the JSON) decide ESI / ICU need.
    Returns lookups used to write readable audit lines.
    """
    def one(sql, *params):
        return conn.execute(sql, params).fetchone()

    facts = {}  # ref -> (esi_level, requires_icu); a filtered call is (None, 0)
    for ref, inc in by_ref.items():
        if saved:
            row = one("SELECT esi_level, requires_icu, status FROM incidents WHERE id = ?",
                      inc.get("incident_id"))
            if row is None:
                raise PlanValidationError(f"incident '{ref}' (#{inc.get('incident_id')}) no longer exists")
            if inc.get("is_prank_or_non_medical"):
                if row["status"] != "FILTERED" or row["esi_level"] is not None:
                    raise PlanValidationError(
                        f"incident '{ref}' (#{inc['incident_id']}) is {row['status']}, not FILTERED: the plan is out of date")
                facts[ref] = (None, 0)
                continue
            if row["status"] != "PENDING":
                raise PlanValidationError(
                    f"incident '{ref}' (#{inc['incident_id']}) is now {row['status']}, not PENDING: "
                    "the plan is out of date, reject it and plan again")
            facts[ref] = (row["esi_level"], row["requires_icu"])
        else:
            facts[ref] = (inc["esi_level"], int(inc["requires_icu"]))   # (None, 0) for a prank / non-medical call

    preempted_ids = {p["ambulance_id"] for p in plan_data.get("preemptions", [])}
    assignment_of = {a["ambulance_id"]: a for a in plan_data.get("assignments", [])}
    look = {"facts": facts, "ambulances": {}, "hospitals": {}, "old_incidents": {}}

    for a in plan_data.get("assignments", []):
        amb = one("SELECT id, unit_code, status FROM ambulances WHERE id = ?", a["ambulance_id"])
        if amb is None:
            raise PlanValidationError(f"ambulance {a['ambulance_id']} does not exist")
        if amb["status"] not in DISPATCHABLE and a["ambulance_id"] not in preempted_ids:
            raise PlanValidationError(
                f"{amb['unit_code']} is {amb['status']}, not AVAILABLE or RETURNING: the plan is out of date")
        hosp = one("SELECT id, name, level, has_icu FROM hospitals WHERE id = ?", a["hospital_id"])
        if hosp is None:
            raise PlanValidationError(f"hospital {a['hospital_id']} does not exist")
        esi, needs_icu = facts[a["incident_ref"]]
        # Project rule: ESI 1-2 (and any ICU case) go ONLY to a Level 5/6 hospital with an ICU.
        if (esi <= 2 or needs_icu) and not (hosp["has_icu"] == 1 and hosp["level"] >= 5):
            raise PlanValidationError(
                f"incident '{a['incident_ref']}' (ESI {esi}) cannot go to {hosp['name']}: "
                "critical cases need a Level 5/6 hospital with an ICU")
        look["ambulances"][amb["id"]] = dict(amb)
        look["hospitals"][hosp["id"]] = dict(hosp)

    for p in plan_data.get("preemptions", []):
        amb = one("SELECT id, unit_code, status, current_incident_id, current_esi_level "
                  "FROM ambulances WHERE id = ?", p["ambulance_id"])
        if amb is None:
            raise PlanValidationError(f"ambulance {p['ambulance_id']} does not exist")
        if amb["status"] != "BUSY" or amb["current_incident_id"] != p["incident_id"]:
            raise PlanValidationError(
                f"{amb['unit_code']} is not currently serving incident #{p['incident_id']}")
        new = assignment_of.get(p["ambulance_id"])
        if new is None:
            raise PlanValidationError(
                f"{amb['unit_code']} may only be preempted for an incident that this same plan assigns to it")
        new_esi = facts[new["incident_ref"]][0]
        allowed = _preemptable_levels(new_esi)
        allowed_text = "/".join(str(level) for level in allowed)
        if not allowed:
            raise PlanValidationError(
                f"{amb['unit_code']} cannot be preempted for an ESI {new_esi} incident: "
                "only ESI 1 and ESI 2 incidents may divert a unit")
        if amb["current_esi_level"] is None or amb["current_esi_level"] not in allowed:
            raise PlanValidationError(
                f"{amb['unit_code']} is serving ESI {amb['current_esi_level']}: "
                f"an ESI {new_esi} incident may only divert a unit serving ESI {allowed_text}")
        old = one("SELECT id, esi_level, requires_icu, status FROM incidents WHERE id = ?", p["incident_id"])
        if (old is None or old["status"] != "ASSIGNED" or old["esi_level"] is None
                or old["esi_level"] not in allowed or old["requires_icu"]):
            raise PlanValidationError(
                f"incident #{p['incident_id']} cannot be preempted "
                f"(it must be an ASSIGNED ESI {allowed_text} case that needs no ICU)")
        look["ambulances"].setdefault(amb["id"], dict(amb))
        look["old_incidents"][old["id"]] = dict(old)
    return look


# --------------------------------------------------------------------------
# 1. Save a proposal (no ambulance / ICU bed is touched)
# --------------------------------------------------------------------------

def save_proposed_plan(plan_id: str, plan_data: dict) -> dict:
    """Store a plan as WAITING_FOR_APPROVAL.

    New incidents are inserted as PENDING. Their database ids are written back
    into plan_data (in place) and into the stored JSON. An incident that
    already carries an "incident_id" of a PENDING row (re-planning after a
    rejection) is reused instead of inserted again. A medical incident flagged "human_override": true whose row is
    still FILTERED is the one exception: it is reset to PENDING (filter_reason cleared) and logged as
    HUMAN_OVERRIDE_REPLAN inside this same transaction. The reverse also exists: a prank-flagged incident marked
    "neutral_retriage": true whose row is PENDING goes back to FILTERED (esi NULL) and is logged NEUTRAL_RETRIAGE_FILTERED.
    """
    if not isinstance(plan_id, str) or not plan_id.strip():
        raise PlanValidationError("plan_id must be a non-empty string")
    plan_id = plan_id.strip()
    _validate_structure(plan_data)

    work = copy.deepcopy(plan_data)  # caller's dict changes only after a successful commit
    by_ref = {inc["ref"]: inc for inc in work["incidents"]}

    with _transaction() as conn:
        if conn.execute("SELECT 1 FROM dispatch_plans WHERE plan_id = ?", (plan_id,)).fetchone():
            raise PlanValidationError(f"plan_id '{plan_id}' already exists")
        _check_against_database(conn, work, by_ref, saved=False)

        filter_reason_of = {f["incident_ref"]: f["reason"].strip() for f in work.get("filtered_calls", [])}
        for inc in work["incidents"]:
            if inc.get("is_prank_or_non_medical"):
                # Not a medical case: stored as FILTERED with no ESI level at once (it needs no human decision about
                # a unit or a bed), never PENDING and never DEFERRED.
                if inc.get("incident_id") is None:
                    cur = conn.execute(
                        "INSERT INTO incidents (raw_text, esi_level, requires_icu, status, filter_reason, lat, lon) "
                        "VALUES (?, NULL, 0, 'FILTERED', ?, ?, ?)",
                        (inc["raw_text"], filter_reason_of[inc["ref"]], inc["lat"], inc["lon"]))
                    inc["incident_id"] = cur.lastrowid
                else:
                    row = conn.execute("SELECT status FROM incidents WHERE id = ?", (inc["incident_id"],)).fetchone()
                    if inc.get("neutral_retriage") and row is not None and row["status"] == "PENDING":
                        # NEUTRAL RE-TRIAGE: Gemini (no forced mode) decided a PENDING call is a prank after all, e.g.
                        # the operator revoked a human override. It goes back to FILTERED with NO ESI level, in the same
                        # transaction as the new plan, so it can never stay "ESI 5" forever.
                        conn.execute(
                            "UPDATE incidents SET status = 'FILTERED', esi_level = NULL, requires_icu = 0, "
                            "assigned_ambulance_id = NULL, assigned_hospital_id = NULL, deferral_reason = NULL, "
                            "filter_reason = ? WHERE id = ? AND status = 'PENDING'",
                            (filter_reason_of[inc["ref"]], inc["incident_id"]))
                        note = (work.get("override_note") or "").strip()
                        _log(conn, plan_id, "NEUTRAL_RETRIAGE_FILTERED",
                             f"Incident #{inc['incident_id']}: operator rejection of plan {work.get('replaces_plan_id')} "
                             f"triggered a neutral Gemini re-triage ({work.get('retriage_trigger') or 'n/a'}). "
                             f"Not a medical call: PENDING -> FILTERED (esi NULL, NONE). Operator note: {note or '(none)'}.")
                    elif row is None or row["status"] != "FILTERED":
                        raise PlanValidationError(f"incident #{inc['incident_id']} is not a filtered call")
                _log(conn, plan_id, "INCIDENT_FILTERED",
                     f"Incident #{inc['incident_id']} (NONE \u2014 Non-Medical) filtered as prank call \u2014 "
                     f"rejected (not deferred): {filter_reason_of[inc['ref']]}")
            elif inc.get("incident_id") is None:
                cur = conn.execute(
                    "INSERT INTO incidents (raw_text, esi_level, requires_icu, status, lat, lon) "
                    "VALUES (?, ?, ?, 'PENDING', ?, ?)",
                    (inc["raw_text"], inc["esi_level"], int(inc["requires_icu"]), inc["lat"], inc["lon"]),
                )
                inc["incident_id"] = cur.lastrowid
            else:
                row = conn.execute("SELECT status FROM incidents WHERE id = ?",
                                   (inc["incident_id"],)).fetchone()
                if inc.get("human_override") and row is not None and row["status"] == "FILTERED":
                    # HUMAN OVERRIDE of the AI prank filter (the operator rejected a plan of filtered calls): the call
                    # becomes a medical PENDING incident with the ESI level Gemini just gave it. Same transaction as
                    # the new plan, so either everything happens or the call stays FILTERED.
                    conn.execute(
                        "UPDATE incidents SET status = 'PENDING', filter_reason = NULL, deferral_reason = NULL, "
                        "esi_level = ?, requires_icu = ? WHERE id = ? AND status = 'FILTERED'",
                        (inc["esi_level"], int(inc["requires_icu"]), inc["incident_id"]))
                    note = (work.get("override_note") or "").strip()
                    _log(conn, plan_id, "HUMAN_OVERRIDE_REPLAN",
                         f"Incident #{inc['incident_id']}: operator rejection of plan {work.get('replaces_plan_id')} "
                         f"overrode the AI prank filter. FILTERED -> PENDING, re-triaged as ESI {inc['esi_level']}"
                         f"{' (ICU)' if int(inc['requires_icu']) else ''}. Operator note: {note or '(none)'}.")
                    continue
                if row is None or row["status"] != "PENDING":
                    raise PlanValidationError(
                        f"incident #{inc['incident_id']} cannot be re-planned (it is not PENDING)")
                conn.execute("UPDATE incidents SET esi_level = ?, requires_icu = ? WHERE id = ?",
                             (inc["esi_level"], int(inc["requires_icu"]), inc["incident_id"]))
                if inc.get("neutral_retriage"):
                    _log(conn, plan_id, "NEUTRAL_RETRIAGE_MEDICAL",
                         f"Incident #{inc['incident_id']}: neutral Gemini re-triage kept it medical, "
                         f"ESI {inc.get('previous_esi_level')} -> ESI {inc['esi_level']}"
                         f"{' (ICU)' if int(inc['requires_icu']) else ''}.")

        for item in work.get("assignments", []) + work.get("deferrals", []) + work.get("filtered_calls", []):
            item["incident_id"] = by_ref[item["incident_ref"]]["incident_id"]

        conn.execute("INSERT INTO dispatch_plans (plan_id, status, plan_json) VALUES (?, ?, ?)",
                     (plan_id, WAITING, json.dumps(work, ensure_ascii=False, allow_nan=False)))
        _log(conn, plan_id, "PLAN_PROPOSED",
             f"Plan {plan_id} proposed: {len(work['incidents'])} incident(s), "
             f"{len(work.get('assignments', []))} dispatch(es), "
             f"{len(work.get('preemptions', []))} preemption(s), "
             f"{len(work.get('deferrals', []))} deferral(s), "
             f"{len(work.get('filtered_calls', []))} filtered call(s). Waiting for human approval.")

    plan_data.clear()
    plan_data.update(work)
    return {
        "plan_id": plan_id,
        "status": WAITING,
        "incident_ids": {ref: inc["incident_id"] for ref, inc in by_ref.items()},
        "plan_data": plan_data,
    }


# --------------------------------------------------------------------------
# 2. Human decision
# --------------------------------------------------------------------------

def execute_dispatch_plan(plan_id: str, decision: str, operator_note: str = "",
                          fetch_routes: bool = True) -> dict:
    """Apply a human APPROVED / REJECTED decision to a waiting plan.

    The database changes are one transaction: all of them happen or none.
    Road paths are fetched AFTER that commit, so a slow or offline routing
    server can never undo or delay an approved dispatch. Pass
    fetch_routes=False to skip them and call attach_route_geometries()
    later (for example in a background task).
    """
    if not isinstance(decision, str):
        raise ValueError("decision must be 'APPROVED' or 'REJECTED'")
    decision = decision.strip().upper()
    if decision not in (APPROVED, REJECTED):
        raise ValueError(f"decision must be 'APPROVED' or 'REJECTED', got {decision!r}")
    note = (operator_note or "").strip()

    try:
        with _transaction() as conn:
            row = conn.execute("SELECT status, plan_json FROM dispatch_plans WHERE plan_id = ?",
                               (plan_id,)).fetchone()
            if row is None:
                raise ValueError(f"Plan '{plan_id}' not found")
            if row["status"] != WAITING:
                raise ValueError(f"Plan '{plan_id}' is already {row['status']}; "
                                 f"only {WAITING} plans can be decided")
            plan_data = json.loads(row["plan_json"])
            if decision == REJECTED:
                return _apply_rejection(conn, plan_id, note)
            summary = _apply_approval(conn, plan_id, plan_data, note)
    except PlanValidationError as exc:
        # The transaction was rolled back; keep a record that the attempt failed.
        with _transaction() as conn:
            _log(conn, plan_id, "APPROVAL_FAILED", f"Approval of {plan_id} refused: {exc}")
        raise

    summary["routes"] = {"attached": 0, "failed": 0, "skipped": True}
    if fetch_routes:
        enriched = attach_route_geometries(plan_id)
        assignments = enriched.get("assignments", [])
        attached = sum(1 for a in assignments if a.get("route_geometry"))
        summary["routes"] = {"attached": attached, "failed": len(assignments) - attached, "skipped": False}
        summary["plan_data"] = enriched
    return summary


def _apply_rejection(conn, plan_id, note):
    conn.execute("UPDATE dispatch_plans SET status = ?, decided_at = CURRENT_TIMESTAMP "
                 "WHERE plan_id = ?", (REJECTED, plan_id))
    _log(conn, plan_id, "PLAN_REJECTED",
         f"Plan {plan_id} rejected by operator. Note: {note or '(none)'}. "
         "No ambulance or hospital was changed.")
    return {"plan_id": plan_id, "decision": REJECTED, "status": REJECTED, "operator_note": note}


def _live_origins(conn, assignments):
    """{ambulance_id: {lat, lon, from_returning: True}} for every assigned unit that is RETURNING right now.

    The point comes from tools.live_position, which is paced by the active simulation speed (tools.set_sim_speed): at 6x
    a unit re-dispatched mid-route starts exactly where the 6x-paced drive had taken it, never at a 1x position.
    """
    ids = [a["ambulance_id"] for a in assignments]
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    now = datetime.now(timezone.utc)
    origins = {}
    for unit in conn.execute(f"SELECT * FROM ambulances WHERE id IN ({marks}) AND status = 'RETURNING'", ids):
        pos = tools.live_position(unit, now)
        origins[unit["id"]] = {"lat": round(pos["lat"], 6), "lon": round(pos["lon"], 6), "from_returning": True}
    return origins


def _apply_approval(conn, plan_id, plan_data, note):
    by_ref = _validate_structure(plan_data)
    look = _check_against_database(conn, plan_data, by_ref, saved=True)
    facts = look["facts"]
    id_of = {ref: inc["incident_id"] for ref, inc in by_ref.items()}

    conn.execute("UPDATE dispatch_plans SET status = ?, decided_at = CURRENT_TIMESTAMP "
                 "WHERE plan_id = ?", (APPROVED, plan_id))
    _log(conn, plan_id, "PLAN_APPROVED", f"Plan {plan_id} approved by operator. Note: {note or '(none)'}")

    preempted, dispatched, deferred = [], [], []

    # A RETURNING unit that is dispatched leaves from where it IS on the road home, not from its base. The live
    # point is read here, BEFORE the assignment clears its return leg, and written into the plan (route_origin) in
    # this same transaction, so the approval and the origin can never get out of step.
    origins = _live_origins(conn, plan_data.get("assignments", []))

    # Preemptions first: they free the unit and push the minor case back to the queue.
    for p in plan_data.get("preemptions", []):
        amb = look["ambulances"][p["ambulance_id"]]
        old = look["old_incidents"][p["incident_id"]]
        new_ref = next(a["incident_ref"] for a in plan_data["assignments"]
                       if a["ambulance_id"] == p["ambulance_id"])
        reason = (p.get("reason") or "").strip() or DEFAULT_PREEMPT_REASON
        conn.execute("UPDATE incidents SET status = 'DEFERRED', deferral_reason = ?, "
                     "assigned_ambulance_id = NULL, assigned_hospital_id = NULL WHERE id = ?",
                     (reason, p["incident_id"]))
        conn.execute("UPDATE ambulances SET status = 'AVAILABLE', current_incident_id = NULL, "
                     f"current_esi_level = NULL, target_hospital_id = NULL, {_CLEAR_RETURN_SQL} WHERE id = ?",
                     (p["ambulance_id"],))
        _log(conn, plan_id, "UNIT_PREEMPTED",
             f"{amb['unit_code']} diverted from incident #{p['incident_id']} (ESI {old['esi_level']}) "
             f"to incident #{id_of[new_ref]} (ESI {facts[new_ref][0]}). "
             f"Incident #{p['incident_id']} deferred: {reason}")
        preempted.append({"unit_code": amb["unit_code"], "ambulance_id": amb["id"],
                          "incident_id": p["incident_id"], "reason": reason})

    for a in plan_data.get("assignments", []):
        ref = a["incident_ref"]
        esi, needs_icu = facts[ref]
        amb, hosp = look["ambulances"][a["ambulance_id"]], look["hospitals"][a["hospital_id"]]
        # A RETURNING unit that is re-dispatched stops its return leg (the tracking columns are cleared).
        conn.execute("UPDATE ambulances SET status = 'BUSY', current_incident_id = ?, "
                     f"current_esi_level = ?, target_hospital_id = ?, {_CLEAR_RETURN_SQL} WHERE id = ?",
                     (id_of[ref], esi, hosp["id"], amb["id"]))
        conn.execute("UPDATE incidents SET status = 'ASSIGNED', assigned_ambulance_id = ?, "
                     "assigned_hospital_id = ?, deferral_reason = NULL WHERE id = ?",
                     (amb["id"], hosp["id"], id_of[ref]))
        if needs_icu:
            conn.execute("UPDATE hospitals SET icu_beds_available = MAX(icu_beds_available - 1, 0) "
                         "WHERE id = ?", (hosp["id"],))
        eta = a.get("eta_to_incident_min")
        _log(conn, plan_id, "UNIT_DISPATCHED",
             f"{amb['unit_code']} dispatched to incident #{id_of[ref]} (ESI {esi}) -> {hosp['name']}"
             f"{' (ICU bed reserved)' if needs_icu else ''}"
             f"{f'; ETA to patient {eta} min' if eta is not None else ''}")
        dispatched.append({"unit_code": amb["unit_code"], "ambulance_id": amb["id"],
                           "incident_id": id_of[ref], "esi_level": esi, "requires_icu": bool(needs_icu),
                           "hospital_id": hosp["id"], "hospital_name": hosp["name"],
                           "eta_to_incident_min": eta})

    if origins:
        for a in plan_data["assignments"]:
            if a["ambulance_id"] in origins:
                a["route_origin"] = origins[a["ambulance_id"]]
                a["from_returning"] = True
        conn.execute("UPDATE dispatch_plans SET plan_json = ? WHERE plan_id = ?",
                     (json.dumps(plan_data, ensure_ascii=False, allow_nan=False), plan_id))
        for d in dispatched:
            o = origins.get(d["ambulance_id"])
            if o:
                d["route_origin"] = o
                _log(conn, plan_id, "RETURNING_UNIT_REDISPATCHED",
                     f"{d['unit_code']} was RETURNING to its base and is dispatched from its live position "
                     f"({o['lat']}, {o['lon']}), not from its base. The return leg is cleared.")

    for d in plan_data.get("deferrals", []):
        ref = d["incident_ref"]
        conn.execute("UPDATE incidents SET status = 'DEFERRED', deferral_reason = ?, "
                     "assigned_ambulance_id = NULL, assigned_hospital_id = NULL WHERE id = ?",
                     (d["reason"].strip(), id_of[ref]))
        _log(conn, plan_id, "INCIDENT_DEFERRED",
             f"Incident #{id_of[ref]} (ESI {facts[ref][0]}) deferred: {d['reason'].strip()}")
        deferred.append({"incident_id": id_of[ref], "esi_level": facts[ref][0], "reason": d["reason"].strip()})

    # Filtered calls were already stored (status FILTERED) and logged (INCIDENT_FILTERED) when the plan was saved.
    filtered = [{"incident_id": id_of[f["incident_ref"]], "reason": f["reason"].strip()}
                for f in plan_data.get("filtered_calls", [])]

    return {"plan_id": plan_id, "decision": APPROVED, "status": APPROVED, "operator_note": note,
            "dispatched": dispatched, "preempted": preempted, "deferred": deferred, "filtered": filtered,
            "plan_data": plan_data}


# --------------------------------------------------------------------------
# 3. Street routes for the map (approved plans only)
# --------------------------------------------------------------------------

def attach_route_geometries(plan_id: str) -> dict:
    """Fetch road paths ambulance -> incident -> hospital for an APPROVED plan.

    Each assignment gets "route_geometry" ([[lat, lon], ...] for Leaflet) and
    "route_eta_min". If routing is unavailable the assignment keeps
    route_geometry = [] and the dispatch stays valid. Returns the stored plan.

    Cost: 4 OSRM requests per unit, and the public server allows about one per
    second, so 10 units take roughly 40 seconds there.
    """
    with closing(database.get_connection()) as conn:
        row = conn.execute("SELECT status, plan_json FROM dispatch_plans WHERE plan_id = ?",
                           (plan_id,)).fetchone()
        if row is None:
            raise ValueError(f"Plan '{plan_id}' not found")
        if row["status"] != APPROVED:
            raise ValueError(f"Plan '{plan_id}' is {row['status']}: routes are only drawn for APPROVED plans")
        plan_data = json.loads(row["plan_json"])
        ambulances = {r["id"]: r for r in conn.execute("SELECT id, unit_code, lat, lon FROM ambulances")}
        hospitals = {r["id"]: r for r in conn.execute("SELECT id, lat, lon FROM hospitals")}

    incidents = {inc["ref"]: inc for inc in plan_data["incidents"]}
    unavailable = []
    for a in plan_data.get("assignments", []):
        amb, hosp, inc = ambulances[a["ambulance_id"]], hospitals[a["hospital_id"]], incidents[a["incident_ref"]]
        origin = a.get("route_origin") or {"lat": amb["lat"], "lon": amb["lon"]}   # a mid-route dispatch starts at its live point
        try:
            to_patient = tools.fetch_single_route(origin["lat"], origin["lon"], inc["lat"], inc["lon"])
            to_hospital = tools.fetch_single_route(inc["lat"], inc["lon"], hosp["lat"], hosp["lon"])
        except osrm_client.OSRMError:
            a["route_geometry"] = []
            a["route_eta_min"] = None
            unavailable.append(amb["unit_code"])
            continue
        a["route_geometry"] = to_patient["geometry"] + to_hospital["geometry"]
        etas = (to_patient["eta_minutes"], to_hospital["eta_minutes"])
        a["route_eta_min"] = {
            "to_incident": etas[0], "to_hospital": etas[1],
            "total": round(sum(etas), 1) if None not in etas else None,
        }

    with _transaction() as conn:
        conn.execute("UPDATE dispatch_plans SET plan_json = ? WHERE plan_id = ?",
                     (json.dumps(plan_data, ensure_ascii=False, allow_nan=False), plan_id))
        if unavailable:
            _log(conn, plan_id, "ROUTE_UNAVAILABLE",
                 f"Road paths could not be drawn for {', '.join(unavailable)} "
                 "(routing server unreachable). The dispatch itself is unaffected.")
    return plan_data


# --------------------------------------------------------------------------
# 3b. Hand-over, deferred queue and the RETURNING leg
# --------------------------------------------------------------------------
#
#   base -> patient -> hospital -> hand-over  ==>  complete_handover(unit)   (unit is still AT THE HOSPITAL)
#       the incident becomes COMPLETED (completed_at = now) in every case
#       a DEFERRED incident can be served -> unit stays BUSY and is sent straight on   {"status": "reassigned"}
#       nothing waiting, base is far      -> unit becomes RETURNING; the road path hospital -> base, its start
#                                            time and ETA are stored on the unit      {"status": "returning_to_base",
#                                                                                      "unit_status": "RETURNING"}
#       nothing waiting, already at base  -> unit is AVAILABLE at once (no leg to drive)
#   RETURNING -> AVAILABLE when the unit reaches its base: complete_return() / report_return_position() /
#   tick_returning_units(). A plan may re-dispatch a RETURNING unit before that (see DISPATCHABLE).

def _metres_between(lat1, lon1, lat2, lon2):
    """Flat-earth distance in metres: exact enough inside one city, and the same maths as the dashboard."""
    k = math.cos(math.radians((lat1 + lat2) / 2))
    return math.hypot((lat2 - lat1) * 110574, (lon2 - lon1) * 111320 * k)


def _pick_deferred(conn, from_lat, from_lon):
    """The DEFERRED incident this unit should take next, and the hospital it goes to. (None, None) if none can be served.

    Order: most severe first (esi_level ASC); equal severity -> closest to the unit; then id ASC.
    A candidate that no hospital can take right now (no free ICU bed) is skipped, not allowed to block the queue.
    A prank / non-medical call is FILTERED, not DEFERRED, so it can never be picked.
    """
    deferred = conn.execute(
        "SELECT id, raw_text, esi_level, requires_icu, lat, lon FROM incidents "
        "WHERE status = 'DEFERRED' ORDER BY esi_level ASC, id ASC").fetchall()
    deferred = sorted(deferred, key=lambda i: (i["esi_level"] if i["esi_level"] is not None else 6,
                                               _metres_between(from_lat, from_lon, i["lat"], i["lon"]), i["id"]))
    hospitals = conn.execute("SELECT * FROM hospitals ORDER BY id").fetchall()
    for inc in deferred:
        needs_icu = bool(inc["requires_icu"])
        # Same safety rule as planned dispatches: ESI 1-2 and ICU cases only go to a Level 5/6 hospital with an ICU.
        critical = needs_icu or (inc["esi_level"] is not None and inc["esi_level"] <= 2)
        options = [h for h in hospitals if not critical or (h["has_icu"] == 1 and h["level"] >= 5)]
        if needs_icu:
            options = [h for h in options if h["icu_beds_available"] > 0]
        if not options:
            continue
        dest = min(options, key=lambda h: (_metres_between(inc["lat"], inc["lon"], h["lat"], h["lon"]), h["id"]))
        return inc, dest
    return None, None


def _fetch_auto_route(origin, incident, dest):
    """Road path origin -> patient -> hospital. Falls back to straight lines if OSRM cannot answer."""
    try:
        to_patient = tools.fetch_single_route(origin[0], origin[1], incident["lat"], incident["lon"])
        to_hospital = tools.fetch_single_route(incident["lat"], incident["lon"], dest["lat"], dest["lon"])
        geometry = to_patient["geometry"] + to_hospital["geometry"]
        if len(geometry) < 2:
            raise ValueError("empty road path")
        return {"geometry": geometry, "eta_to_incident_min": to_patient["eta_minutes"],
                "eta_to_hospital_min": to_hospital["eta_minutes"], "straight": False}
    except (osrm_client.OSRMError, KeyError, IndexError, ValueError, TypeError) as error:
        log.warning("OSRM unavailable for the deferred dispatch, using straight lines: %s", error)
        return {"geometry": [[origin[0], origin[1]], [incident["lat"], incident["lon"]], [dest["lat"], dest["lon"]]],
                "eta_to_incident_min": None, "eta_to_hospital_min": None, "straight": True}


def _fetch_return_leg(origin, base):
    """Road path hospital -> base and its ETA in minutes. A straight line (ETA estimated) if OSRM cannot answer."""
    try:
        leg = tools.fetch_single_route(origin[0], origin[1], base[0], base[1])
        geometry = leg["geometry"]
        if len(geometry) < 2:
            raise ValueError("empty road path")
        eta = leg.get("eta_minutes")
        return {"geometry": geometry, "eta_min": float(eta) if _is_number(eta) else None, "straight": False}
    except (osrm_client.OSRMError, KeyError, IndexError, ValueError, TypeError) as error:
        log.warning("OSRM unavailable for the return trip, using a straight line: %s", error)
        metres = _metres_between(origin[0], origin[1], base[0], base[1])
        return {"geometry": [[origin[0], origin[1]], [base[0], base[1]]],
                "eta_min": round(metres / FALLBACK_SPEED_M_PER_MIN, 1), "straight": True}


def _read_completion(conn, ambulance_id, expected_incident):
    """What finishing this unit's run means right now (reads only).

    Returns (early_answer, context). early_answer is a ready response when there is nothing to complete.
    """
    unit = conn.execute("SELECT * FROM ambulances WHERE id = ?", (ambulance_id,)).fetchone()
    if unit is None:
        raise HandoverError(f"Ambulance {ambulance_id} not found", 404)

    if unit["status"] != BUSY or unit["current_incident_id"] is None:
        if unit["status"] in (RETURNING, BUSY):      # hand-over already reported: the unit is on its way home
            return {"ambulance_id": unit["id"], "unit_code": unit["unit_code"], "status": "returning_to_base",
                    "unit_status": unit["status"], "incident_id": None, "already_completed": True}, None
        return {"ambulance_id": unit["id"], "unit_code": unit["unit_code"], "status": unit["status"],
                "incident_id": None, "already_available": True}, None

    incident_id = unit["current_incident_id"]
    if expected_incident is not None and expected_incident != incident_id:
        raise HandoverError(f"{unit['unit_code']} now serves incident #{incident_id}, not #{expected_incident}. "
                            "Nothing was changed.", 409)

    incident = conn.execute("SELECT id, esi_level, requires_icu, assigned_hospital_id FROM incidents "
                            "WHERE id = ?", (incident_id,)).fetchone()
    hospital_id = (incident["assigned_hospital_id"] if incident else None) or unit["target_hospital_id"]
    hospital = (conn.execute("SELECT id, name, lat, lon FROM hospitals WHERE id = ?", (hospital_id,)).fetchone()
                if hospital_id is not None else None)
    # The unit stands at the hospital where it just delivered the patient (its base stays in ambulances.lat/lon).
    drop = (hospital["lat"], hospital["lon"]) if hospital else (unit["lat"], unit["lon"])
    next_incident, dest = _pick_deferred(conn, drop[0], drop[1])
    return None, {"unit": unit, "incident_id": incident_id, "incident": incident, "hospital": hospital,
                  "drop": drop, "next_incident": next_incident, "dest": dest}


def complete_handover(ambulance_id: int, expected_incident_id: int | None = None) -> dict:
    """The patient was handed over at the hospital (the unit is still there). Close the run and decide what's next.

    One transaction:
      - the incident -> COMPLETED (completed_at = now), one MISSION_COMPLETED audit line.
      - a DEFERRED incident can be served: the most severe one this unit (and a hospital) can take is dispatched at
        once. The unit stays BUSY, an ICU bed is reserved if needed, an APPROVED "AUTO-..." plan holds the road route
        hospital -> patient -> hospital, one DEFERRED_DISPATCHED audit line.
        Answer: {"status": "reassigned", "unit_status": "BUSY", "next_assignment": {...}}
      - nothing waiting and the base is more than AT_BASE_METRES away: the unit becomes RETURNING. The road path
        hospital -> base, the start time and the ETA are stored on the unit (return_route_json / return_started_at /
        return_eta_min); one MISSION_COMPLETED audit line.
        Answer: {"status": "returning_to_base", "unit_status": "RETURNING", "return_route_geometry": [...], ...}
      - nothing waiting and the unit is already at its base: AVAILABLE at once, no leg to drive.
    The unit's own lat/lon are its permanent base and are never changed. The ICU bed of the finished patient is NOT
    given back (the patient is still in the hospital).

    Safe to call twice (already_completed / already_available). Raises HandoverError: 404 unknown unit, 409 the unit
    now serves a different incident than expected_incident_id (nothing is changed).
    """
    for attempt in range(3):
        # 1) Read-only look (no lock held), so the slow routing calls below never block other writers.
        with closing(database.get_connection()) as conn:
            early, ctx = _read_completion(conn, ambulance_id, expected_incident_id)
        if early is not None:
            return early

        planned = route = return_leg = None     # (incident id, hospital id) the routes were fetched for
        base = (ctx["unit"]["lat"], ctx["unit"]["lon"])
        if ctx["next_incident"] is not None:
            planned = (ctx["next_incident"]["id"], ctx["dest"]["id"])
            route = _fetch_auto_route(ctx["drop"], ctx["next_incident"], ctx["dest"])
        elif _metres_between(*ctx["drop"], *base) > AT_BASE_METRES:
            return_leg = _fetch_return_leg(ctx["drop"], base)

        # 2) Write, after checking again that nothing changed while the routes were being fetched.
        with _transaction() as conn:             # BEGIN IMMEDIATE: two tabs finishing the same run cannot both write
            early, ctx = _read_completion(conn, ambulance_id, expected_incident_id)
            if early is not None:
                return early
            now_planned = ((ctx["next_incident"]["id"], ctx["dest"]["id"])
                           if ctx["next_incident"] is not None else None)
            if now_planned != planned and attempt < 2:
                continue                         # the queue or the ICU beds changed meanwhile: rolled back, plan again
            if now_planned is not None and route is None:
                # Only reachable on the last attempt after a change: no time to route, draw straight lines.
                route = {"geometry": [list(ctx["drop"]), [ctx["next_incident"]["lat"], ctx["next_incident"]["lon"]],
                                      [ctx["dest"]["lat"], ctx["dest"]["lon"]]],
                         "eta_to_incident_min": None, "eta_to_hospital_min": None, "straight": True}
            if now_planned is None and return_leg is None and \
                    _metres_between(*ctx["drop"], ctx["unit"]["lat"], ctx["unit"]["lon"]) > AT_BASE_METRES:
                return_leg = _fetch_return_leg(ctx["drop"], (ctx["unit"]["lat"], ctx["unit"]["lon"]))
                # (a queue that emptied during the routing call: the leg is fetched here, one quick call)
            return _write_completion(conn, ctx, route, return_leg)
    raise HandoverError("The queue kept changing; please try again.", 409)   # not reachable in practice


def _write_completion(conn, ctx, route, return_leg):
    """Apply the decision inside the caller's transaction and build the answer."""
    unit, incident, hospital = ctx["unit"], ctx["incident"], ctx["hospital"]
    incident_id, nxt, dest = ctx["incident_id"], ctx["next_incident"], ctx["dest"]
    ambulance_id = unit["id"]
    where = hospital["name"] if hospital else "the hospital"

    # The plan that sent the unit out, read from the dispatch line (NULL if unknown). Auto-dispatched runs are
    # logged as DEFERRED_DISPATCHED in the same wording, so a chain of runs keeps finding its own plan.
    dispatched = conn.execute(
        "SELECT plan_id FROM audit_logs WHERE action_type IN ('UNIT_DISPATCHED', 'DEFERRED_DISPATCHED') "
        "AND details LIKE ? ORDER BY id DESC LIMIT 1",
        (f"{unit['unit_code']} dispatched to incident #{incident_id} %",)).fetchone()
    plan_of_run = dispatched["plan_id"] if dispatched else None

    esi = incident["esi_level"] if incident else unit["current_esi_level"]
    icu_note = " The reserved ICU bed stays occupied." if incident and incident["requires_icu"] else ""
    conn.execute("UPDATE incidents SET status = 'COMPLETED', completed_at = CURRENT_TIMESTAMP WHERE id = ?", (incident_id,))

    base_answer = {"ambulance_id": ambulance_id, "unit_code": unit["unit_code"], "incident_id": incident_id,
                   "incident_status": "COMPLETED", "already_available": False}

    # ---- a deferred incident is waiting: go straight there (the unit stays BUSY) ---------------------------
    if nxt is not None:
        conn.execute("UPDATE incidents SET status = 'ASSIGNED', assigned_ambulance_id = ?, assigned_hospital_id = ?, "
                     "deferral_reason = NULL WHERE id = ?", (ambulance_id, dest["id"], nxt["id"]))
        conn.execute("UPDATE ambulances SET status = 'BUSY', current_incident_id = ?, current_esi_level = ?, "
                     f"target_hospital_id = ?, {_CLEAR_RETURN_SQL} WHERE id = ?",
                     (nxt["id"], nxt["esi_level"], dest["id"], ambulance_id))
        if nxt["requires_icu"]:
            conn.execute("UPDATE hospitals SET icu_beds_available = icu_beds_available - 1 "
                         "WHERE id = ? AND icu_beds_available > 0", (dest["id"],))

        plan_id = f"{AUTO_PLAN_PREFIX}{secrets.token_hex(3).upper()}"
        ref = f"D{nxt['id']}"
        eta_in, eta_out = route["eta_to_incident_min"], route["eta_to_hospital_min"]
        assignment = {
            "incident_ref": ref, "incident_id": nxt["id"], "ambulance_id": ambulance_id,
            "unit_code": unit["unit_code"], "hospital_id": dest["id"], "hospital_name": dest["name"],
            "eta_to_incident_min": eta_in, "eta_to_hospital_min": eta_out,
            "route_geometry": route["geometry"],
            "route_eta_min": {"to_incident": eta_in, "to_hospital": eta_out,
                              "total": round(eta_in + eta_out, 1) if None not in (eta_in, eta_out) else None},
            "reassigned": True,                                   # the run starts at a hospital, not at the unit's base
            "from_hospital_id": hospital["id"] if hospital else None,
        }
        plan_data = {
            "auto_dispatch": True,
            "incidents": [{"ref": ref, "incident_id": nxt["id"], "raw_text": nxt["raw_text"],
                           "esi_level": nxt["esi_level"], "requires_icu": int(nxt["requires_icu"]),
                           "lat": nxt["lat"], "lon": nxt["lon"]}],
            "assignments": [assignment], "deferrals": [], "preemptions": [],
        }
        conn.execute("INSERT INTO dispatch_plans (plan_id, status, plan_json, decided_at) "
                     "VALUES (?, 'APPROVED', ?, CURRENT_TIMESTAMP)",
                     (plan_id, json.dumps(plan_data, ensure_ascii=False, allow_nan=False)))

        _log(conn, plan_of_run, "MISSION_COMPLETED",
             f"{unit['unit_code']} completed incident #{incident_id} (ESI {esi}): patient handed "
             f"over at {where}.{icu_note}")
        _log(conn, plan_id, "DEFERRED_DISPATCHED",
             f"{unit['unit_code']} dispatched to incident #{nxt['id']} (ESI {nxt['esi_level']}) -> {dest['name']}"
             f"{' (ICU bed reserved)' if nxt['requires_icu'] else ''}: cleared handover of incident "
             f"#{incident_id} at {where} and was immediately sent to this deferred incident "
             f"instead of returning to base."
             f"{' Road routing was unavailable, so a straight line is shown.' if route['straight'] else ''}")
        next_assignment = {
            "plan_id": plan_id, "ambulance_id": ambulance_id, "unit_code": unit["unit_code"],
            "incident_id": nxt["id"], "incident_ref": ref, "hospital_id": dest["id"], "hospital_name": dest["name"],
            "eta_to_incident_min": eta_in, "eta_to_hospital_min": eta_out,
            "route_ready": True, "route_geometry": route["geometry"],
            "reassigned": True, "from_hospital_id": assignment["from_hospital_id"],
            "incident": {"id": nxt["id"], "esi_level": nxt["esi_level"], "requires_icu": int(nxt["requires_icu"]),
                         "lat": nxt["lat"], "lon": nxt["lon"]},
        }
        return {**base_answer, "status": "reassigned", "unit_status": BUSY, "next_assignment": next_assignment}

    # ---- nothing waiting: drive home (RETURNING), or stay AVAILABLE if the unit is already at its base -----------
    if return_leg is None:
        conn.execute("UPDATE ambulances SET current_incident_id = NULL, current_esi_level = NULL, "
                     f"target_hospital_id = NULL, status = 'AVAILABLE', {_CLEAR_RETURN_SQL} WHERE id = ?",
                     (ambulance_id,))
        _log(conn, plan_of_run, "MISSION_COMPLETED",
             f"{unit['unit_code']} completed incident #{incident_id} (ESI {esi}): patient handed over at {where}. "
             f"No deferred incident can be served and the unit is already at its base, so it is AVAILABLE.{icu_note}")
        return {**base_answer, "status": "returning_to_base", "already_at_base": True, "unit_status": AVAILABLE,
                "return_route_geometry": None, "return_eta_min": None}

    conn.execute("UPDATE ambulances SET current_incident_id = NULL, current_esi_level = NULL, "
                 "target_hospital_id = NULL, status = 'RETURNING', return_route_json = ?, "
                 "return_started_at = CURRENT_TIMESTAMP, return_eta_min = ? WHERE id = ?",
                 (json.dumps(return_leg["geometry"], allow_nan=False), return_leg["eta_min"], ambulance_id))
    eta_text = f"ETA {return_leg['eta_min']} min" if return_leg["eta_min"] is not None else "ETA unknown"
    _log(conn, plan_of_run, "MISSION_COMPLETED",
         f"{unit['unit_code']} completed incident #{incident_id} (ESI {esi}): patient handed over at {where}. "
         f"No deferred incident can be served, so the unit is RETURNING to its base ({eta_text}"
         f"{', straight line: road routing unavailable' if return_leg['straight'] else ''}); "
         f"it can still be dispatched on the way.{icu_note}")
    return {**base_answer, "status": "returning_to_base", "already_at_base": False, "unit_status": RETURNING,
            "return_route_geometry": return_leg["geometry"], "return_eta_min": return_leg["eta_min"],
            "return_straight_line": return_leg["straight"]}


def complete_return(ambulance_id: int) -> dict:
    """A RETURNING unit reached its base: it becomes stationary AVAILABLE and the return-leg tracking is cleared.

    Safe to call twice: an AVAILABLE unit answers {"already_available": True} and nothing changes. A unit that
    serves an incident (it was re-dispatched on the way home) raises HandoverError(409) and nothing changes. A
    unit an older version left BUSY with no incident is repaired to AVAILABLE as well.
    """
    with _transaction() as conn:
        unit = conn.execute("SELECT * FROM ambulances WHERE id = ?", (ambulance_id,)).fetchone()
        if unit is None:
            raise HandoverError(f"Ambulance {ambulance_id} not found", 404)
        if unit["status"] == AVAILABLE:
            return {"ambulance_id": unit["id"], "unit_code": unit["unit_code"], "status": AVAILABLE,
                    "already_available": True}
        if unit["current_incident_id"] is not None:
            raise HandoverError(f"{unit['unit_code']} is serving incident #{unit['current_incident_id']}. "
                                "Nothing was changed.", 409)
        conn.execute("UPDATE ambulances SET status = 'AVAILABLE', current_incident_id = NULL, "
                     f"current_esi_level = NULL, target_hospital_id = NULL, {_CLEAR_RETURN_SQL} WHERE id = ?",
                     (ambulance_id,))
        _log(conn, None, "UNIT_RETURNED", f"{unit['unit_code']} arrived back at its base and is AVAILABLE.")
    return {"ambulance_id": ambulance_id, "unit_code": unit["unit_code"], "status": AVAILABLE,
            "already_available": False}


def report_return_position(ambulance_id: int, lat: float, lon: float) -> dict:
    """The map reports where a RETURNING unit is now. Within AT_BASE_METRES of (base_lat, base_lon) -> AVAILABLE.

    A unit that is not RETURNING (re-dispatched in the meantime, or already home) is left alone.
    -> {"arrived": bool, "status": <unit status>, "distance_to_base_m": float}
    """
    if not (_is_number(lat) and -90 <= lat <= 90 and _is_number(lon) and -180 <= lon <= 180):
        raise HandoverError("lat/lon must be valid numbers", 422)
    with closing(database.get_connection()) as conn:
        unit = conn.execute("SELECT id, status, lat, lon FROM ambulances WHERE id = ?", (ambulance_id,)).fetchone()
    if unit is None:
        raise HandoverError(f"Ambulance {ambulance_id} not found", 404)
    distance = round(_metres_between(lat, lon, unit["lat"], unit["lon"]), 1)
    if unit["status"] != RETURNING or distance > AT_BASE_METRES:
        return {"arrived": False, "status": unit["status"], "distance_to_base_m": distance}
    try:
        complete_return(ambulance_id)
    except HandoverError:        # re-dispatched between the read and the write: it is busy, not home
        with closing(database.get_connection()) as conn:
            now = conn.execute("SELECT status FROM ambulances WHERE id = ?", (ambulance_id,)).fetchone()["status"]
        return {"arrived": False, "status": now, "distance_to_base_m": distance}
    return {"arrived": True, "status": AVAILABLE, "distance_to_base_m": distance}


def tick_returning_units(now: datetime | None = None) -> list:
    """Time-based arrival: every RETURNING unit that has driven its whole return leg becomes AVAILABLE.

    "Driven the whole leg" is decided by tools.live_position (the same maths the map uses): the time since
    return_started_at reached the stored ETA, or the ETA estimated from the path length when none is stored. That time
    is SIMULATED time (real time x the active sim speed), so at 6x a 6-minute leg ends after 1 real minute. A unit
    whose leg is unusable (no start time, or a missing / damaged path) can never "arrive" by the clock, so it is
    brought home at once instead of staying RETURNING for ever. Returns the unit codes that arrived.
    """
    now = now or datetime.now(timezone.utc)
    with closing(database.get_connection()) as conn:
        rows = conn.execute("SELECT * FROM ambulances WHERE status = 'RETURNING'").fetchall()
    arrived = []
    for row in rows:
        progress = tools.live_position(row, now)["progress"]
        if row["return_started_at"] is not None and progress is not None and progress < 1.0:
            continue
        try:
            answer = complete_return(row["id"])
        except HandoverError:
            continue
        if not answer["already_available"]:
            arrived.append(row["unit_code"])
    return arrived


# --------------------------------------------------------------------------
# 4. After-action report
# --------------------------------------------------------------------------

def generate_after_action_report() -> dict:
    """Metrics, deferred cases, ICU beds left and the full audit trail."""
    with closing(database.get_connection()) as conn:
        conn.execute("BEGIN")  # one consistent snapshot for every query below
        incidents = [dict(r) for r in conn.execute("SELECT * FROM incidents ORDER BY id")]
        ambulances = [dict(r) for r in conn.execute("SELECT * FROM ambulances ORDER BY unit_code")]
        hospitals = [dict(r) for r in conn.execute("SELECT * FROM hospitals ORDER BY id")]
        plans = [dict(r) for r in conn.execute("SELECT * FROM dispatch_plans ORDER BY created_at, plan_id")]
        audit = [dict(r) for r in conn.execute("SELECT * FROM audit_logs ORDER BY id")]

    def count(rows, key, value):
        return sum(1 for r in rows if r[key] == value)

    # Average ETA: only units that are STILL on the case they were dispatched to.
    # A unit later preempted is not counted for its abandoned case.
    current = {i["id"]: i for i in incidents if i["status"] in ("ASSIGNED", "COMPLETED")}
    etas = []
    for plan in plans:
        if plan["status"] != APPROVED:
            continue
        data = json.loads(plan["plan_json"])
        id_of = {inc["ref"]: inc.get("incident_id") for inc in data.get("incidents", [])}
        for a in data.get("assignments", []):
            inc = current.get(id_of.get(a.get("incident_ref")))
            if inc is None or inc["assigned_ambulance_id"] != a.get("ambulance_id"):
                continue
            eta = a.get("eta_to_incident_min")
            if eta is None:
                eta = (a.get("route_eta_min") or {}).get("to_incident")
            if _is_number(eta):
                etas.append(float(eta))

    time_series, time_series_error = _build_time_series(incidents, plans)

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "summary_metrics": {
            "total_incidents": len(incidents),                         # every call received, filtered ones included
            "total_medical_incidents": sum(1 for i in incidents if i["status"] != "FILTERED"),
            "total_filtered": count(incidents, "status", "FILTERED"),  # prank / non-medical: never part of any ESI or deferred count
            "incidents_by_esi": {level: count(incidents, "esi_level", level) for level in range(1, 6)},
            "incidents_by_status": {s: count(incidents, "status", s)
                                    for s in ("PENDING", "ASSIGNED", "DEFERRED", "COMPLETED", "FILTERED")},
            "total_assigned": sum(1 for i in incidents if i["status"] in ("ASSIGNED", "COMPLETED")),
            "total_deferred": count(incidents, "status", "DEFERRED"),
            "ambulances_busy": count(ambulances, "status", "BUSY"),
            "ambulances_available": count(ambulances, "status", "AVAILABLE"),
            "ambulances_returning": count(ambulances, "status", "RETURNING"),
            "total_preemptions": count(audit, "action_type", "UNIT_PREEMPTED"),
            "plans_by_status": {s: count(plans, "status", s) for s in (WAITING, APPROVED, REJECTED)},
            "average_eta_minutes": round(sum(etas) / len(etas), 1) if etas else None,
            "eta_cases_counted": len(etas),
        },
        "deferred_cases": [
            {"incident_id": i["id"], "raw_text": i["raw_text"], "esi_level": i["esi_level"],
             "deferral_reason": i["deferral_reason"]}
            for i in incidents if i["status"] == "DEFERRED"
        ],
        "filtered_calls": [
            {"incident_id": i["id"], "raw_text": i["raw_text"], "esi_level": None,
             "filter_reason": i["filter_reason"]}
            for i in incidents if i["status"] == "FILTERED"
        ],
        "hospitals_status": [
            {"id": h["id"], "name": h["name"], "level": h["level"], "has_icu": bool(h["has_icu"]),
             "icu_beds_available": h["icu_beds_available"]}
            for h in hospitals
        ],
        "audit_trail": audit,
        # Chart data for the report (backend/analytics.py). Extra key only: nothing above changes.
        "time_series": time_series,
        # Empty text when all is well; otherwise the reason the chart data is missing, so the page can show it.
        "time_series_error": time_series_error,
    }


def _build_time_series(incidents, plans):
    """-> (time_series, error_text). Analytics must never be able to break the report: a problem means no chart
    data plus a readable reason (also written to the server log), and the rest of the report still works."""
    try:
        return analytics.build_time_series(incidents, plans), ""
    except Exception as error:  # noqa: BLE001 - deliberately broad, see the docstring
        log.exception("Time-series analytics failed")
        return None, f"{type(error).__name__}: {error}"


def generate_time_series() -> dict:
    """Only the chart data (GET /api/analytics/time-series): the same snapshot rules as the full report, no audit trail."""
    with closing(database.get_connection()) as conn:
        conn.execute("BEGIN")  # one consistent snapshot
        incidents = [dict(r) for r in conn.execute("SELECT * FROM incidents ORDER BY id")]
        plans = [dict(r) for r in conn.execute("SELECT * FROM dispatch_plans ORDER BY created_at, plan_id")]
    time_series, time_series_error = _build_time_series(incidents, plans)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "time_series": time_series,
        "time_series_error": time_series_error,
    }


# --------------------------------------------------------------------------
# Verification: python backend\executor.py
# --------------------------------------------------------------------------

if __name__ == "__main__":
    database.setup_database()

    # The test ends with reset_database(), so refuse to run over real demo data.
    with closing(database.get_connection()) as conn:
        used = sum(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                   for t in ("incidents", "dispatch_plans", "audit_logs"))
    if used and "--force" not in sys.argv:
        print(f"STOPPED: the database already holds {used} incident/plan/audit row(s).")
        print("This test finishes with reset_database(), which would DELETE them.")
        print("Run it again with --force if you really want that.")
        raise SystemExit(1)
    if used:
        database.reset_database()  # --force: the checks below need a clean start

    failures = []

    def check(label, condition):
        print(f"  [{'PASS' if condition else 'FAIL'}] {label}")
        if not condition:
            failures.append(label)

    def fetch(sql, *params):
        with closing(database.get_connection()) as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def _raises(call):
        """True if call() is refused with a ValueError."""
        try:
            call()
        except ValueError:
            return True
        return False

    def expect_error(label, call):
        check(label, _raises(call))

    def incident(ref, text, esi, icu, near):
        return {"ref": ref, "raw_text": text, "esi_level": esi, "requires_icu": icu,
                "lat": near["lat"] + 0.003, "lon": near["lon"] + 0.003}

    try:
        free = tools.fetch_available_ambulances()
        hospitals = tools.fetch_hospitals()
        icu_hospital = next(h for h in hospitals if h["has_icu"] and h["level"] >= 5)
        plain_hospital = next(h for h in hospitals if not h["has_icu"])
        a1, a2, a3 = free[0], free[1], free[2]
        beds_before = icu_hospital["icu_beds_available"]

        print("\n[1] PLAN-TEST-01: 1 critical dispatch + 1 minor deferral")
        plan = {
            "incidents": [
                incident("T1", "Man collapsed, not breathing (TEST)", 1, 1, a1),
                incident("T2", "Mild headache and runny nose (TEST)", 5, 0, a2),
            ],
            "assignments": [{"incident_ref": "T1", "ambulance_id": a1["id"],
                             "hospital_id": icu_hospital["id"], "eta_to_incident_min": 4.2}],
            "deferrals": [{"incident_ref": "T2", "reason": "No unit can be spared; reserved for critical cases"}],
        }
        saved = save_proposed_plan("PLAN-TEST-01", plan)
        check("incident ids mapped back into plan_data", all(i.get("incident_id") for i in plan["incidents"]))
        check("plan status is WAITING_FOR_APPROVAL",
              fetch("SELECT status FROM dispatch_plans WHERE plan_id='PLAN-TEST-01'")[0]["status"] == WAITING)
        check("incidents saved as PENDING",
              [r["status"] for r in fetch("SELECT status FROM incidents")] == ["PENDING", "PENDING"])
        check("all ambulances still AVAILABLE while waiting",
              len(tools.fetch_available_ambulances()) == len(free))
        check("ICU beds untouched while waiting",
              fetch("SELECT icu_beds_available b FROM hospitals WHERE id=?", icu_hospital["id"])[0]["b"] == beds_before)
        check("PLAN_PROPOSED logged", bool(fetch("SELECT 1 FROM audit_logs WHERE action_type='PLAN_PROPOSED'")))
        expect_error("invalid decision is refused", lambda: execute_dispatch_plan("PLAN-TEST-01", "maybe"))
        expect_error("unknown plan is refused", lambda: execute_dispatch_plan("NOPE", "APPROVED"))

        print("\n[2] Approve PLAN-TEST-01 (real road routes are requested now)")
        result = execute_dispatch_plan("PLAN-TEST-01", " approved ", "Verified by test")
        unit = fetch("SELECT * FROM ambulances WHERE id=?", a1["id"])[0]
        check("ambulance is BUSY with ESI 1, incident and hospital set",
              unit["status"] == "BUSY" and unit["current_esi_level"] == 1
              and unit["current_incident_id"] == saved["incident_ids"]["T1"]
              and unit["target_hospital_id"] == icu_hospital["id"])
        check("critical incident ASSIGNED",
              fetch("SELECT status FROM incidents WHERE id=?", saved["incident_ids"]["T1"])[0]["status"] == "ASSIGNED")
        check("minor incident DEFERRED with a reason",
              fetch("SELECT status, deferral_reason r FROM incidents WHERE id=?", saved["incident_ids"]["T2"])[0]["r"]
              is not None)
        check("ICU bed count dropped by 1",
              fetch("SELECT icu_beds_available b FROM hospitals WHERE id=?", icu_hospital["id"])[0]["b"] == beds_before - 1)
        actions = {r["action_type"] for r in fetch("SELECT action_type FROM audit_logs")}
        check("audit has PLAN_APPROVED, UNIT_DISPATCHED, INCIDENT_DEFERRED",
              {"PLAN_APPROVED", "UNIT_DISPATCHED", "INCIDENT_DEFERRED"} <= actions)
        routes = result["routes"]
        print(f"      routes attached: {routes['attached']}, unavailable: {routes['failed']}"
              f" (answered by {osrm_client.get_last_endpoint()})")
        check("approving the same plan twice is refused",
              _raises(lambda: execute_dispatch_plan("PLAN-TEST-01", "APPROVED")))

        print("\n[3] Preemption: ESI 5 case served, then a sudden ESI 1 arrives")
        save_proposed_plan("PLAN-TEST-02", {
            "incidents": [incident("M1", "Small cut on a finger (TEST)", 5, 0, a2)],
            "assignments": [{"incident_ref": "M1", "ambulance_id": a2["id"], "hospital_id": plain_hospital["id"]}],
        })
        execute_dispatch_plan("PLAN-TEST-02", "APPROVED", fetch_routes=False)
        minor_id = fetch("SELECT current_incident_id c FROM ambulances WHERE id=?", a2["id"])[0]["c"]
        p3 = {
            "incidents": [incident("C1", "Stabbed in the chest, gasping (TEST)", 1, 1, a2)],
            "assignments": [{"incident_ref": "C1", "ambulance_id": a2["id"], "hospital_id": icu_hospital["id"]}],
            "preemptions": [{"ambulance_id": a2["id"], "incident_id": minor_id}],
        }
        s3 = save_proposed_plan("PLAN-TEST-03", p3)
        execute_dispatch_plan("PLAN-TEST-03", "APPROVED", fetch_routes=False)
        unit = fetch("SELECT * FROM ambulances WHERE id=?", a2["id"])[0]
        old = fetch("SELECT status, deferral_reason r FROM incidents WHERE id=?", minor_id)[0]
        check("unit now serves the ESI 1 case", unit["current_esi_level"] == 1
              and unit["current_incident_id"] == s3["incident_ids"]["C1"])
        check("minor case DEFERRED with the preemption reason",
              old["status"] == "DEFERRED" and "ESI 1" in old["r"])
        check("UNIT_PREEMPTED logged", bool(fetch("SELECT 1 FROM audit_logs WHERE action_type='UNIT_PREEMPTED'")))
        check("a unit serving an ESI 1 case cannot be preempted",
              _raises(lambda: save_proposed_plan("PLAN-TEST-X", {
                  "incidents": [incident("C2", "Another critical (TEST)", 1, 1, a2)],
                  "assignments": [{"incident_ref": "C2", "ambulance_id": a2["id"], "hospital_id": icu_hospital["id"]}],
                  "preemptions": [{"ambulance_id": a2["id"], "incident_id": s3["incident_ids"]["C1"]}]})))
        check("ESI 1 to a hospital without ICU is refused",
              _raises(lambda: save_proposed_plan("PLAN-TEST-Y", {
                  "incidents": [incident("C3", "Critical (TEST)", 1, 1, a3)],
                  "assignments": [{"incident_ref": "C3", "ambulance_id": a3["id"], "hospital_id": plain_hospital["id"]}]})))

        print("\n[4] Rejection leaves units and beds unchanged")
        beds = fetch("SELECT id, icu_beds_available b FROM hospitals ORDER BY id")
        busy = len(fetch("SELECT 1 FROM ambulances WHERE status='BUSY'"))
        save_proposed_plan("PLAN-TEST-04", {
            "incidents": [incident("X1", "Chest pain (TEST)", 2, 1, a3)],
            "assignments": [{"incident_ref": "X1", "ambulance_id": a3["id"], "hospital_id": icu_hospital["id"]}],
        })
        execute_dispatch_plan("PLAN-TEST-04", "REJECTED", "Operator disagrees")
        check("ambulances and ICU beds unchanged",
              fetch("SELECT id, icu_beds_available b FROM hospitals ORDER BY id") == beds
              and len(fetch("SELECT 1 FROM ambulances WHERE status='BUSY'")) == busy)
        check("PLAN_REJECTED logged with the note",
              "Operator disagrees" in fetch("SELECT details d FROM audit_logs WHERE action_type='PLAN_REJECTED'")[0]["d"])

        print("\n[5] After-action report")
        report = generate_after_action_report()
        m = report["summary_metrics"]
        print(f"      incidents={m['total_incidents']} by ESI={m['incidents_by_esi']} "
              f"assigned={m['total_assigned']} deferred={m['total_deferred']}")
        print(f"      busy={m['ambulances_busy']} available={m['ambulances_available']} "
              f"preemptions={m['total_preemptions']} avg ETA={m['average_eta_minutes']}")
        check("report counts match the test", m["total_preemptions"] == 1 and m["ambulances_busy"] == 2
              and m["total_assigned"] == 2 and m["total_deferred"] == 2)
        check("audit trail is chronological and complete",
              [r["id"] for r in report["audit_trail"]] == sorted(r["id"] for r in report["audit_trail"])
              and len(report["audit_trail"]) >= 10)
        check("deferred cases list reasons", all(c["deferral_reason"] for c in report["deferred_cases"]))
        json.dumps(report, allow_nan=False)
        check("report is valid JSON", True)

        print("\n[6] Prank / non-medical call: FILTERED, no ESI, never DEFERRED")
        deferred_before = m["total_deferred"]
        prank = incident("K1", "Please bring me shawarma (TEST)", None, 0, a3)
        prank["is_prank_or_non_medical"] = True
        prank["prank_reason"] = "Food order."
        real5 = incident("K2", "Mild cold, awake and stable (TEST)", 5, 0, a3)
        s6 = save_proposed_plan("PLAN-TEST-06", {
            "incidents": [prank, real5],
            "assignments": [{"incident_ref": "K2", "ambulance_id": a3["id"], "hospital_id": plain_hospital["id"]}],
            "filtered_calls": [{"incident_ref": "K1", "reason": "Filtered as non-medical / prank call \u2014 Food order."}],
        })
        row = fetch("SELECT status, esi_level, requires_icu, filter_reason, deferral_reason FROM incidents WHERE id=?",
                    s6["incident_ids"]["K1"])[0]
        check("prank saved as FILTERED with esi_level NULL and a filter reason",
              row["status"] == "FILTERED" and row["esi_level"] is None and row["requires_icu"] == 0
              and row["filter_reason"] and row["deferral_reason"] is None)
        log6 = fetch("SELECT action_type, details FROM audit_logs WHERE plan_id='PLAN-TEST-06'")
        filt = [r for r in log6 if r["action_type"] == "INCIDENT_FILTERED"]
        check("INCIDENT_FILTERED logged in the agreed wording",
              len(filt) == 1 and f"Incident #{s6['incident_ids']['K1']} (NONE \u2014 Non-Medical) filtered as prank call "
              "\u2014 rejected (not deferred):" in filt[0]["details"])
        execute_dispatch_plan("PLAN-TEST-06", "APPROVED", fetch_routes=False)
        check("the prank never produced an INCIDENT_DEFERRED line",
              not any(r["action_type"] == "INCIDENT_DEFERRED" and f"#{s6['incident_ids']['K1']} " in r["details"]
                      for r in fetch("SELECT action_type, details FROM audit_logs")))
        check("a genuine ESI 5 case is dispatched normally",
              fetch("SELECT status FROM incidents WHERE id=?", s6["incident_ids"]["K2"])[0]["status"] == "ASSIGNED")
        r6 = generate_after_action_report()["summary_metrics"]
        check("report counts FILTERED apart from DEFERRED",
              r6["total_filtered"] == 1 and r6["total_deferred"] == deferred_before
              and r6["incidents_by_status"]["FILTERED"] == 1 and r6["incidents_by_esi"][5] == m["incidents_by_esi"][5] + 1)
        check("report lists the filtered call separately",
              [c["incident_id"] for c in generate_after_action_report()["filtered_calls"]] == [s6["incident_ids"]["K1"]]
              and s6["incident_ids"]["K1"] not in [c["incident_id"] for c in generate_after_action_report()["deferred_cases"]])
        check("a prank cannot be assigned an ambulance",
              _raises(lambda: save_proposed_plan("PLAN-TEST-07", {
                  "incidents": [dict(prank, ref="K3")],
                  "assignments": [{"incident_ref": "K3", "ambulance_id": a3["id"], "hospital_id": plain_hospital["id"]}]})))
        check("a prank cannot be deferred",
              _raises(lambda: save_proposed_plan("PLAN-TEST-08", {
                  "incidents": [dict(prank, ref="K4")], "deferrals": [{"incident_ref": "K4", "reason": "wait"}]})))
        check("a prank cannot carry an ESI level",
              _raises(lambda: save_proposed_plan("PLAN-TEST-09", {
                  "incidents": [dict(prank, ref="K5", esi_level=5)],
                  "filtered_calls": [{"incident_ref": "K5", "reason": "x"}]})))

        print("\n[7] Hand-over: deferred case waiting -> BUSY; queue empty -> RETURNING -> AVAILABLE at the base")
        waiting = fetch("SELECT id FROM incidents WHERE status='DEFERRED'")
        check("a deferred case is waiting for the test", len(waiting) >= 1)
        r_busy = complete_handover(a3["id"])
        check("deferred waiting: unit is re-dispatched and stays BUSY",
              r_busy["status"] == "reassigned" and r_busy["unit_status"] == "BUSY"
              and fetch("SELECT status FROM ambulances WHERE id=?", a3["id"])[0]["status"] == "BUSY")
        with closing(database.get_connection()) as conn, conn:
            conn.execute("UPDATE incidents SET status='COMPLETED' WHERE status='DEFERRED'")  # empty the queue
        r_ret = complete_handover(a1["id"])
        unit = fetch("SELECT * FROM ambulances WHERE id=?", a1["id"])[0]
        check("queue empty: unit is RETURNING with its leg tracked",
              r_ret["unit_status"] == "RETURNING" and unit["status"] == "RETURNING"
              and unit["current_incident_id"] is None and unit["return_started_at"] is not None
              and len(json.loads(unit["return_route_json"])) >= 2)
        check("hand-over twice is harmless", complete_handover(a1["id"]).get("already_completed") is True)
        far = report_return_position(a1["id"], unit["lat"] + 0.01, unit["lon"])
        check("far from the base: still RETURNING", far["arrived"] is False and far["status"] == "RETURNING")
        near = report_return_position(a1["id"], unit["lat"], unit["lon"])
        unit = fetch("SELECT * FROM ambulances WHERE id=?", a1["id"])[0]
        check("reached the base: stationary AVAILABLE, tracking cleared",
              near["arrived"] and unit["status"] == "AVAILABLE" and unit["return_route_json"] is None
              and unit["return_started_at"] is None and unit["return_eta_min"] is None)
        check("UNIT_RETURNED logged", bool(fetch("SELECT 1 FROM audit_logs WHERE action_type='UNIT_RETURNED'")))
    finally:
        database.reset_database()
        print("\nDatabase reset: clean for the next step.")

    if failures:
        print(f"FAILED: {len(failures)} check(s) did not pass.")
        raise SystemExit(1)
    print("SUCCESS: Vanguard Knights executor is ready.")