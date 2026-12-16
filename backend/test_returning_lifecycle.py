"""
test_returning_lifecycle.py - full self-test of the RETURNING ambulance lifecycle (Stage 3).

    python backend\\test_returning_lifecycle.py

Needs NO Gemini key, NO internet and NO running server (same harness as test_incident_lifecycle.py): a temporary
database, a fake Gemini for triage, straight-line travel times / road paths instead of OSRM. The real agent.py,
executor.py, tools.py, database.py and main.py code runs; the endpoint functions are called directly.

  A  HAND-OVER      /complete with nothing queued -> RETURNING (unit_status "RETURNING", leg stored); base < 30 m from
                    the hospital -> AVAILABLE at once (29 m / 31 m boundary); repeated /complete is harmless
  B  DEFERRED       /complete with a servable deferred case -> straight to BUSY (never RETURNING); an unservable one
                    (no free ICU bed) does not block the unit from returning
  C  STATE/POSITION GET /api/state exposes live_lat, live_lon, return_progress, return_eta_remaining_min, return_route;
                    the live point moves towards the base; POST /position -> AVAILABLE within 30 m of the base only
  D  RE-DISPATCH    batch run, /api/incidents/urgent (typed text, blank = random, map pin) arriving while a unit is
                    RETURNING: it is dispatched at once, zero false deferrals, route_origin = its LIVE point, OSRM and
                    ETA computed from route_origin, return leg cleared, unit BUSY. Also: arrival before approval,
                    approval straight through executor.py, rejection of such a plan
  E  ARRIVAL        tick_returning_units / /arrived_base / GET /api/state tick -> AVAILABLE with the return columns cleared
  F  RESET          /api/reset puts every RETURNING unit back to AVAILABLE at its seeded base
  G  MIGRATION      an old database whose CHECK does not know RETURNING is upgraded without losing a unit
"""

import importlib
import json
import math
import os
import sqlite3
import sys
import tempfile
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


# --------------------------------------------------------------------------
# Stand-ins for packages that may be missing (same ones as test_reject_replan.py)
# --------------------------------------------------------------------------

def _missing(name):
    try:
        importlib.import_module(name)
        return False
    except ImportError:
        return True


def _install_stubs():
    if _missing("pydantic"):
        m = types.ModuleType("pydantic")

        class _F:
            def __init__(self, default=None, **kw):
                self.default = default

        def Field(default=None, **kw):
            return _F(default)

        class BaseModel:
            def __init__(self, **kw):
                for name in getattr(type(self), "__annotations__", {}):
                    dflt = getattr(type(self), name, None)
                    setattr(self, name, kw.get(name, dflt.default if isinstance(dflt, _F) else dflt))

            @classmethod
            def model_validate(cls, obj):
                return obj if isinstance(obj, cls) else cls(**obj)

        m.BaseModel, m.Field = BaseModel, Field
        sys.modules["pydantic"] = m
    if _missing("langchain_core"):
        pkg, msgs = types.ModuleType("langchain_core"), types.ModuleType("langchain_core.messages")

        class _Msg:
            def __init__(self, content):
                self.content = content

        msgs.HumanMessage = type("HumanMessage", (_Msg,), {})
        msgs.SystemMessage = type("SystemMessage", (_Msg,), {})
        sys.modules.update({"langchain_core": pkg, "langchain_core.messages": msgs})
    if _missing("langgraph"):
        pkg, graph = types.ModuleType("langgraph"), types.ModuleType("langgraph.graph")

        class StateGraph:
            def __init__(self, _state):
                self.nodes, self.edges = {}, {}

            def add_node(self, name, fn):
                self.nodes[name] = fn

            def add_edge(self, a, b):
                self.edges[a] = b

            def compile(self):
                graph_ = self

                class _Compiled:
                    def invoke(self, state):
                        state, at = dict(state), graph_.edges["__start__"]
                        while at != "__end__":
                            state.update(graph_.nodes[at](state))
                            at = graph_.edges[at]
                        return state
                return _Compiled()

        graph.StateGraph, graph.START, graph.END = StateGraph, "__start__", "__end__"
        sys.modules.update({"langgraph": pkg, "langgraph.graph": graph})
    if _missing("qrcode"):
        from PIL import Image
        qr = types.ModuleType("qrcode")

        class _Img:
            def save(self, target, format=None):
                Image.new("RGB", (60, 60), "white").save(target, format=format or "PNG")
        qr.make = lambda *a, **k: _Img()
        sys.modules["qrcode"] = qr
    if _missing("fastapi"):
        class HTTPException(Exception):
            def __init__(self, status_code, detail=None):
                super().__init__(detail)
                self.status_code, self.detail = status_code, detail

        def _decorator(*a, **k):
            return lambda fn: fn

        class FastAPI:
            def __init__(self, *a, **k):
                pass
            get = post = middleware = exception_handler = _decorator

            def add_middleware(self, *a, **k):
                pass

            def mount(self, *a, **k):
                pass

        fa = types.ModuleType("fastapi")
        fa.FastAPI, fa.HTTPException = FastAPI, HTTPException
        fa.BackgroundTasks = fa.Request = type("X", (), {})
        fa.Body = fa.Header = fa.Query = lambda default=None, **k: default
        enc, exc, cors, resp, static = (types.ModuleType(n) for n in (
            "fastapi.encoders", "fastapi.exceptions", "fastapi.middleware.cors", "fastapi.responses", "fastapi.staticfiles"))
        enc.jsonable_encoder = lambda x: x
        exc.RequestValidationError = type("RequestValidationError", (Exception,), {})
        cors.CORSMiddleware = type("CORSMiddleware", (), {})
        resp.JSONResponse = type("JSONResponse", (), {"__init__": lambda self, *a, **k: None, "render": lambda self, c: c})
        resp.Response = type("Response", (), {"__init__": lambda self, *a, **k: None})
        static.StaticFiles = type("StaticFiles", (), {"__init__": lambda self, *a, **k: None})
        sys.modules.update({"fastapi": fa, "fastapi.encoders": enc, "fastapi.exceptions": exc,
                            "fastapi.middleware": types.ModuleType("fastapi.middleware"),
                            "fastapi.middleware.cors": cors, "fastapi.responses": resp, "fastapi.staticfiles": static})


_install_stubs()

import agent          # noqa: E402
import database       # noqa: E402
import executor       # noqa: E402
import tools          # noqa: E402

# A temporary database: the real data/emergency.db is never touched.
_TMP = tempfile.TemporaryDirectory()
database.DB_PATH = Path(_TMP.name) / "test.db"
agent.DATA_DIR = Path(_TMP.name)          # QR PNGs go here too
os.environ.setdefault("APPROVAL_BASE_URL", "http://127.0.0.1:8000")
os.environ.setdefault("GEMINI_API_KEY", "test-key-not-used")
database.setup_database()

import main           # noqa: E402  (after the DB path is patched)


# --------------------------------------------------------------------------
# Fakes: Gemini triage + OSRM
# --------------------------------------------------------------------------

def _fake_matrix(origins, destinations):
    def minutes(a, b):
        dy, dx = (a[0] - b[0]) * 111.0, (a[1] - b[1]) * 111.0 * math.cos(math.radians(a[0]))
        return round(math.hypot(dx, dy) / 40 * 60 + 0.5, 1)
    return [[minutes(o, d) for d in destinations] for o in origins]


tools.compute_travel_matrix = _fake_matrix
tools.fetch_single_route = lambda lat1, lon1, lat2, lon2: {
    "geometry": [[lat1, lon1], [lat2, lon2]], "eta_minutes": 5.0}


class FakeGemini:
    """Triage by keyword: 'chest' = ESI 2 (ICU), 'PRANK' = filtered, anything else ESI 4."""

    def with_structured_output(self, schema):
        class _Chain:
            def invoke(self, messages):
                human = messages[1].content
                items = json.loads(human[human.index("[{"): human.rindex("}]") + 2])
                out = []
                for it in items:
                    text = it["report"]
                    flagged = "PRANK" in text
                    esi = 2 if "chest" in text else 4
                    out.append(agent.TriageResult(
                        ref=it["ref"], esi_level=5 if flagged else esi, requires_icu=(esi <= 2 and not flagged),
                        clinical_summary="Clinical assessment from the fake triage model.",
                        is_prank_or_non_medical=flagged,
                        prank_reason="The report describes no medical problem." if flagged else None))
                return agent.TriageBatch(results=out)
        return _Chain()


def reports(*texts):
    spots = [(-1.3011, 36.8072), (-1.3069, 36.8347), (-1.3065, 36.8257), (-1.2967, 36.8728)]
    return [{"report_id": f"INC-{i + 1:02d}", "raw_text": t, "lat": spots[i][0], "lon": spots[i][1]}
            for i, t in enumerate(texts)]


def rows(sql, *p):
    conn = database.get_connection()
    try:
        return conn.execute(sql, p).fetchall()
    finally:
        conn.close()


def incident(i):
    return dict(rows("SELECT * FROM incidents WHERE id = ?", i)[0])


def unit(i):
    return dict(rows("SELECT * FROM ambulances WHERE id = ?", i)[0])


def propose(*texts):
    """Triage + allocate: the incidents are PENDING and the plan WAITS FOR HUMAN APPROVAL."""
    return agent.run_batch_dispatch(reports(*texts), llm=FakeGemini())


def approve(plan_id):
    executor.execute_dispatch_plan(plan_id, "APPROVED", "ok", fetch_routes=False)


def state_of(incident_id):
    return next(i for i in main.get_state()["incidents"] if i["id"] == incident_id)


PASSED, FAILED = 0, 0


def check(label, ok):
    global PASSED, FAILED
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}")
    if ok:
        PASSED += 1
    else:
        FAILED += 1


def raises_http(code, fn):
    try:
        fn()
    except main.HTTPException as error:
        return error.status_code == code
    return False



# --------------------------------------------------------------------------
# Test helpers for this file
# --------------------------------------------------------------------------

import incident_generator  # noqa: E402
import osrm_client         # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402

agent._get_llm = lambda: FakeGemini()          # main.urgent_incident / replan reach Gemini only through this

OSRM_CALLS = []                                 # every road leg main._attach_routes asks for: (lat1, lon1, lat2, lon2)
FETCH_CALLS = []                                # every tools.fetch_single_route call (the executor's own route path)


def _fake_get_route(lat1, lon1, lat2, lon2, timeout=None):
    OSRM_CALLS.append((lat1, lon1, lat2, lon2))
    metres = _metres(lat1, lon1, lat2, lon2)
    return (round(metres / 500, 1), [[lat1, lon1], [(lat1 + lat2) / 2, (lon1 + lon2) / 2], [lat2, lon2]])


def _fake_single_route(lat1, lon1, lat2, lon2):
    FETCH_CALLS.append((lat1, lon1, lat2, lon2))
    return {"geometry": [[lat1, lon1], [lat2, lon2]], "eta_minutes": 5.0}


osrm_client.get_route = _fake_get_route
tools.fetch_single_route = _fake_single_route


def _metres(lat1, lon1, lat2, lon2):
    k = math.cos(math.radians((lat1 + lat2) / 2))
    return math.hypot((lat2 - lat1) * 110574, (lon2 - lon1) * 111320 * k)


class FakeBG:
    """Stand-in for fastapi.BackgroundTasks: tasks run when .run() is called, like after the response."""
    def __init__(self):
        self.tasks = []

    def add_task(self, fn, *args, **kwargs):
        self.tasks.append((fn, args, kwargs))

    def run(self):
        for fn, args, kwargs in self.tasks:
            fn(*args, **kwargs)
        self.tasks = []


def http_code(fn):
    try:
        fn()
    except main.HTTPException as error:
        return error.status_code
    return None


def near(a, b, tol_m=25):
    return _metres(a[0], a[1], b[0], b[1]) <= tol_m


def hospital(i):
    return dict(rows("SELECT * FROM hospitals WHERE id = ?", i)[0])


def sql(statement, *params):
    conn = database.get_connection()
    try:
        with conn:
            conn.execute(statement, params)
    finally:
        conn.close()


def base_of(uid):
    u = unit(uid)
    return (u["lat"], u["lon"])


def return_cols_clear(uid):
    u = unit(uid)
    return u["return_route_json"] is None and u["return_started_at"] is None and u["return_eta_min"] is None


def start_run(text="woman with a deep cut on the arm"):
    """Plan + approve one case; returns (incident id, unit id) with the unit BUSY on it."""
    plan = propose(text)
    approve(plan["plan_id"])
    iid = plan["triage"][0]["incident_id"]
    return iid, incident(iid)["assigned_ambulance_id"]


def make_returning(text="woman with a deep cut on the arm"):
    """A unit that handed over and is RETURNING (no deferred case waiting). Returns its id."""
    iid, uid = start_run(text)
    answer = main.complete_mission(uid, main.MissionComplete(incident_id=iid, want_return_route=True))
    assert answer["unit_status"] == "RETURNING", answer
    return uid


def age_return(uid, fraction):
    """Pretend the return leg started so that `fraction` of its ETA has already passed."""
    eta = unit(uid)["return_eta_min"]
    sql("UPDATE ambulances SET return_started_at = datetime('now', ?) WHERE id = ?",
        f"-{int(eta * 60 * fraction)} seconds", uid)


def others_busy(uid):
    """Every other unit is busy on an ESI-less case, so `uid` is the only unit a plan can use (no preemption possible)."""
    sql("UPDATE ambulances SET status = 'BUSY', current_incident_id = 9999 WHERE id != ?", uid)


def free_pool_ids():
    return [a["id"] for a in tools.fetch_available_ambulances()]


def planned_unit(result):
    return [a["ambulance_id"] for a in result["assignments"]]


def run_approval(plan_id):
    """main.approve_plan + the background road-path task. Returns (answer, live point read just before approving)."""
    bg = FakeBG()
    before = {u["id"]: tools.live_position(u) for u in (dict(r) for r in rows("SELECT * FROM ambulances"))}
    answer = main.approve_plan(plan_id, bg, None)
    OSRM_CALLS.clear()
    bg.run()
    return answer, before


def stored_assignment(plan_id, ambulance_id):
    data = json.loads(rows("SELECT plan_json FROM dispatch_plans WHERE plan_id = ?", plan_id)[0][0])
    return next(a for a in data["assignments"] if a["ambulance_id"] == ambulance_id)


def check_redispatch(label, result, uid, tag):
    """The common checks of every 'new case arrives while `uid` is RETURNING' scenario."""
    print(f"  -- {label}")
    check(f"{tag}: the RETURNING unit is the one dispatched, zero deferrals, zero preemptions",
          planned_unit(result) == [uid] and not result["deferrals"] and not result["preemptions"])
    check(f"{tag}: the plan itself marks it as dispatched mid-route (from_returning)",
          result["assignments"][0].get("from_returning") is True)
    check(f"{tag}: nothing changes before a human approves (unit still RETURNING with its leg)",
          unit(uid)["status"] == "RETURNING" and not return_cols_clear(uid))
    answer, before = run_approval(result["plan_id"])
    live = before[uid]
    stored = stored_assignment(result["plan_id"], uid)
    origin = stored.get("route_origin")
    check(f"{tag}: unit is BUSY on the new incident and the return columns are cleared",
          unit(uid)["status"] == "BUSY" and unit(uid)["current_incident_id"] is not None and return_cols_clear(uid))
    check(f"{tag}: route_origin stored = the unit's LIVE mid-route point (not its base)",
          origin is not None and origin.get("from_returning") is True and near((origin["lat"], origin["lon"]), (live["lat"], live["lon"]))
          and _metres(origin["lat"], origin["lon"], *base_of(uid)) > 100)
    check(f"{tag}: OSRM route to the patient starts at route_origin, NOT at base_lat/base_lon",
          bool(OSRM_CALLS) and near(OSRM_CALLS[0][:2], (origin["lat"], origin["lon"]), 1)
          and not near(OSRM_CALLS[0][:2], base_of(uid), 50))
    check(f"{tag}: stored road path begins at route_origin and its ETA was recomputed from there",
          near(stored["route_geometry"][0], (origin["lat"], origin["lon"]), 1) and stored["route_eta_min"]["to_incident"] > 0
          and abs(stored["route_eta_min"]["to_incident"]
                  - round(_metres(origin["lat"], origin["lon"], OSRM_CALLS[0][2], OSRM_CALLS[0][3]) / 500, 1)) < 0.11)
    route = next((r for r in main.get_state()["active_routes"] if r["ambulance_id"] == uid), None)
    check(f"{tag}: GET /api/state active_routes shows from_returning and route_origin",
          route is not None and route["from_returning"] is True and route["route_origin"]["lat"] == origin["lat"])
    check(f"{tag}: audit line RETURNING_UNIT_REDISPATCHED written",
          any("RETURNING" in r[0] for r in rows("SELECT action_type FROM audit_logs WHERE action_type = 'RETURNING_UNIT_REDISPATCHED'")))
    return origin


# ==========================================================================
print("A - HAND-OVER: nothing queued -> RETURNING (or AVAILABLE when the base is < 30 m from the hospital)")
database.reset_database()
iid, uid = start_run()
hosp = hospital(incident(iid)["assigned_hospital_id"])
answer = main.complete_mission(uid, main.MissionComplete(incident_id=iid, want_return_route=True))
u = unit(uid)
check("answer: status returning_to_base and unit_status RETURNING", answer["status"] == "returning_to_base"
      and answer["unit_status"] == "RETURNING" and answer["already_at_base"] is False)
check("database: status RETURNING, no incident / ESI / target hospital", u["status"] == "RETURNING"
      and u["current_incident_id"] is None and u["current_esi_level"] is None and u["target_hospital_id"] is None)
check("the return leg is tracked: path (hospital -> base), start time and ETA stored",
      u["return_started_at"] is not None and u["return_eta_min"] == 5.0
      and near(json.loads(u["return_route_json"])[0], (hosp["lat"], hosp["lon"]), 1)
      and near(json.loads(u["return_route_json"])[-1], base_of(uid), 1))
check("the answer carries the path and ETA", len(answer["return_route_geometry"]) >= 2 and answer["return_eta_min"] == 5.0)
check("the unit's lat/lon are still its permanent base", base_of(uid) == (
      next(a for a in database.AMBULANCES if a[0] == u["unit_code"])[1], next(a for a in database.AMBULANCES if a[0] == u["unit_code"])[2]))
check("incident COMPLETED with completed_at; one MISSION_COMPLETED line that says RETURNING",
      incident(iid)["status"] == "COMPLETED" and bool(incident(iid)["completed_at"])
      and any("RETURNING" in r[0] for r in rows("SELECT details FROM audit_logs WHERE action_type = 'MISSION_COMPLETED'")))
again = main.complete_mission(uid, main.MissionComplete(incident_id=iid))
check("a second /complete is harmless: already_completed, still RETURNING, ONE MISSION_COMPLETED line",
      again.get("already_completed") is True and again["unit_status"] == "RETURNING" and unit(uid)["status"] == "RETURNING"
      and [r[0] for r in rows("SELECT action_type FROM audit_logs")].count("MISSION_COMPLETED") == 1)
check("a RETURNING unit is not 'BUSY': it is in the free pool", uid in free_pool_ids())
check("/complete without want_return_route omits the path from the answer (the state still has it)",
      main.complete_mission(uid, None).get("return_route_geometry", "absent") in ("absent", None))

print("  -- base within 30 m of the hospital")
for metres, expected in ((0, "AVAILABLE"), (29, "AVAILABLE"), (31, "RETURNING")):
    database.reset_database()
    iid, uid = start_run()
    hosp = hospital(incident(iid)["assigned_hospital_id"])
    sql("UPDATE ambulances SET lat = ?, lon = ? WHERE id = ?", hosp["lat"] + metres / 110574, hosp["lon"], uid)
    answer = main.complete_mission(uid, main.MissionComplete(incident_id=iid))
    check(f"base {metres} m from the hospital -> unit_status {expected}",
          answer["unit_status"] == expected and unit(uid)["status"] == expected
          and answer["already_at_base"] is (expected == "AVAILABLE"))
    check(f"base {metres} m from the hospital -> return columns {'clear' if expected == 'AVAILABLE' else 'filled'}",
          return_cols_clear(uid) is (expected == "AVAILABLE"))
    if expected == "AVAILABLE":
        check(f"base {metres} m: the unit is dispatchable and a second /complete says already_available",
              uid in free_pool_ids() and main.complete_mission(uid, None).get("already_available") is True)

database.reset_database()
iid, uid = start_run()
sql("UPDATE ambulances SET status = 'AVAILABLE', current_incident_id = NULL WHERE id = ?", uid)
check("/complete on an AVAILABLE unit answers already_available", main.complete_mission(uid, None).get("already_available") is True)
check("/complete: unknown unit 404, stale incident id 409",
      http_code(lambda: main.complete_mission(999, None)) == 404)
iid, uid = start_run("man with chest pain")
check("a stale incident id answers 409 and changes nothing",
      http_code(lambda: main.complete_mission(uid, main.MissionComplete(incident_id=iid + 50))) == 409
      and unit(uid)["status"] == "BUSY" and incident(iid)["status"] == "ASSIGNED")

print("  -- two browser tabs finish the same run at the same moment")
import threading  # noqa: E402
database.reset_database()
iid, uid = start_run()
barrier, outcomes = threading.Barrier(4), []


def _finish():
    barrier.wait()
    try:
        outcomes.append(main.complete_mission(uid, main.MissionComplete(incident_id=iid)))
    except Exception as error:  # noqa: BLE001
        outcomes.append(error)


threads = [threading.Thread(target=_finish) for _ in range(4)]
for t in threads:
    t.start()
for t in threads:
    t.join()
check("4 simultaneous /complete calls: exactly one hand-over is written, the rest answer already_completed",
      not any(isinstance(o, Exception) for o in outcomes)
      and sum(1 for o in outcomes if not o.get("already_completed")) == 1
      and [r[0] for r in rows("SELECT action_type FROM audit_logs")].count("MISSION_COMPLETED") == 1
      and unit(uid)["status"] == "RETURNING")

print("  -- OSRM down: the return leg falls back to a straight line, the unit still returns")
database.reset_database()
iid, uid = start_run()
good = tools.fetch_single_route
tools.fetch_single_route = lambda *a: (_ for _ in ()).throw(osrm_client.OSRMError("down"))
answer = main.complete_mission(uid, main.MissionComplete(incident_id=iid, want_return_route=True))
tools.fetch_single_route = good
check("RETURNING with a 2-point straight path and an estimated ETA > 0",
      answer["unit_status"] == "RETURNING" and answer["return_straight_line"] is True
      and len(answer["return_route_geometry"]) == 2 and unit(uid)["return_eta_min"] > 0)

# ==========================================================================
print("\nB - HAND-OVER WITH A DEFERRED INCIDENT: straight to BUSY, never RETURNING")
database.reset_database()
iid, uid = start_run()
sql("INSERT INTO incidents (raw_text, esi_level, requires_icu, status, deferral_reason, lat, lon) "
    "VALUES ('leg injury', 3, 0, 'DEFERRED', 'fleet busy', -1.2990, 36.8200)")
did = rows("SELECT id FROM incidents WHERE raw_text = 'leg injury'")[0][0]
answer = main.complete_mission(uid, main.MissionComplete(incident_id=iid))
u = unit(uid)
check("answer: status reassigned, unit_status BUSY, next_assignment with a road path",
      answer["status"] == "reassigned" and answer["unit_status"] == "BUSY"
      and answer["next_assignment"]["incident_id"] == did and len(answer["next_assignment"]["route_geometry"]) >= 2)
check("unit is BUSY on the deferred incident, return columns clear, finished incident COMPLETED",
      u["status"] == "BUSY" and u["current_incident_id"] == did and return_cols_clear(uid)
      and incident(did)["status"] == "ASSIGNED" and incident(did)["assigned_ambulance_id"] == uid
      and incident(iid)["status"] == "COMPLETED")
check("an APPROVED AUTO- plan holds the route (state active_routes)",
      any(r["ambulance_id"] == uid and r["plan_id"].startswith("AUTO-") for r in main.get_state()["active_routes"]))
check("no unit is RETURNING at any point", not rows("SELECT 1 FROM ambulances WHERE status = 'RETURNING'"))

print("  -- an unservable deferred case (ESI 2, ICU, no free bed anywhere) must not trap the unit")
database.reset_database()
iid, uid = start_run()
sql("UPDATE hospitals SET icu_beds_available = 0")
sql("INSERT INTO incidents (raw_text, esi_level, requires_icu, status, deferral_reason, lat, lon) "
    "VALUES ('cardiac arrest', 1, 1, 'DEFERRED', 'no ICU', -1.2990, 36.8200)")
answer = main.complete_mission(uid, main.MissionComplete(incident_id=iid))
check("no bed -> nothing servable -> the unit is RETURNING and the case stays DEFERRED",
      answer["unit_status"] == "RETURNING" and unit(uid)["status"] == "RETURNING"
      and rows("SELECT status FROM incidents WHERE raw_text = 'cardiac arrest'")[0][0] == "DEFERRED")

print("  -- the most severe deferred case is taken first, a lower one keeps waiting")
database.reset_database()
iid, uid = start_run()
sql("INSERT INTO incidents (raw_text, esi_level, requires_icu, status, deferral_reason, lat, lon) VALUES ('minor', 5, 0, 'DEFERRED', 'x', -1.30, 36.82)")
sql("INSERT INTO incidents (raw_text, esi_level, requires_icu, status, deferral_reason, lat, lon) VALUES ('serious', 2, 1, 'DEFERRED', 'x', -1.31, 36.84)")
answer = main.complete_mission(uid, main.MissionComplete(incident_id=iid))
check("ESI 2 first (unit BUSY), the ESI 5 case still DEFERRED",
      answer["unit_status"] == "BUSY" and incident(answer["next_assignment"]["incident_id"])["raw_text"] == "serious"
      and rows("SELECT status FROM incidents WHERE raw_text = 'minor'")[0][0] == "DEFERRED")

# ==========================================================================
print("\nC - GET /api/state LIVE FIELDS and POST /api/ambulances/{id}/position")
database.reset_database()
uid = make_returning()
age_return(uid, 0.5)
state = main.get_state()
su = next(a for a in state["ambulances"] if a["id"] == uid)
live = tools.live_position(unit(uid))
leg = json.loads(unit(uid)["return_route_json"])
check("state: status RETURNING with live_lat, live_lon, return_progress, return_eta_remaining_min, return_route",
      su["status"] == "RETURNING" and all(k in su for k in ("live_lat", "live_lon", "return_progress",
                                                            "return_eta_remaining_min", "return_route"))
      and all(su[k] is not None for k in ("live_lat", "live_lon", "return_progress", "return_eta_remaining_min")))
check("live point is ~half way between the hospital and the base (progress 0.5, ETA left ~2.5 min)",
      0.45 <= su["return_progress"] <= 0.6 and 2.0 <= su["return_eta_remaining_min"] <= 2.8
      and near((su["live_lat"], su["live_lon"]), (live["lat"], live["lon"]), 15)
      and abs(_metres(*leg[0], su["live_lat"], su["live_lon"]) - _metres(*leg[0], *leg[-1]) / 2) < 40)
check("return_route is the stored hospital -> base path; lat/lon stay the base; raw return_route_json not leaked",
      su["return_route"] == [list(p) for p in leg] and (su["lat"], su["lon"]) == base_of(uid) and "return_route_json" not in su)
other = next(a for a in state["ambulances"] if a["id"] != uid)
check("a non-returning unit has the same keys, all null", other["live_lat"] is None and other["live_lon"] is None
      and other["return_progress"] is None and other["return_eta_remaining_min"] is None and other["return_route"] is None)
check("the whole state is JSON-safe", bool(json.dumps(main.sanitize(state))))
age_return(uid, 0.8)
later = next(a for a in main.get_state()["ambulances"] if a["id"] == uid)
check("later the unit is closer to its base and has less ETA left (it moves)",
      _metres(later["live_lat"], later["live_lon"], *base_of(uid)) < _metres(su["live_lat"], su["live_lon"], *base_of(uid))
      and later["return_eta_remaining_min"] < su["return_eta_remaining_min"])
sql("UPDATE ambulances SET status = 'BUSY', current_incident_id = 9999 WHERE id != ?", uid)
check("BUSY units are not reported as returning", all(a["live_lat"] is None for a in main.get_state()["ambulances"] if a["id"] != uid))

print("  -- POST /position")
b = base_of(uid)
far = main.report_position(uid, main.PositionReport(lat=b[0] + 100 / 110574, lon=b[1]))
check("100 m from the base: not arrived, still RETURNING", far["arrived"] is False and far["status"] == "RETURNING"
      and 95 <= far["distance_to_base_m"] <= 105 and unit(uid)["status"] == "RETURNING")
edge = main.report_position(uid, main.PositionReport(lat=b[0] + 35 / 110574, lon=b[1]))
check("35 m from the base: still RETURNING", edge["arrived"] is False and unit(uid)["status"] == "RETURNING")
ok = main.report_position(uid, main.PositionReport(lat=b[0] + 25 / 110574, lon=b[1]))
check("25 m from the base: arrived -> AVAILABLE, return columns cleared",
      ok["arrived"] is True and ok["status"] == "AVAILABLE" and unit(uid)["status"] == "AVAILABLE" and return_cols_clear(uid))
check("UNIT_RETURNED logged", any("arrived back" in r[0] for r in rows("SELECT details FROM audit_logs WHERE action_type = 'UNIT_RETURNED'")))
again = main.report_position(uid, main.PositionReport(lat=b[0], lon=b[1]))
check("a second ping at the base is a no-op (already AVAILABLE)", again["arrived"] is False and again["status"] == "AVAILABLE")
busy_id = next(r[0] for r in rows("SELECT id FROM ambulances WHERE status = 'BUSY'"))
bb = base_of(busy_id)
check("a BUSY unit pinged at its base is never flipped to AVAILABLE",
      main.report_position(busy_id, main.PositionReport(lat=bb[0], lon=bb[1]))["arrived"] is False
      and unit(busy_id)["status"] == "BUSY")
check("position: unknown unit 404; impossible coordinates 422",
      http_code(lambda: main.report_position(999, main.PositionReport(lat=0, lon=0))) == 404
      and http_code(lambda: main.report_position(uid, types.SimpleNamespace(lat=95.0, lon=0.0))) == 422)

# ==========================================================================
print("\nD - A NEW CASE ARRIVES WHILE A UNIT IS RETURNING (zero false deferrals, route from the LIVE point)")

# D1: batch run -----------------------------------------------------------
database.reset_database()
uid = make_returning()
others_busy(uid)
age_return(uid, 0.5)
check("setup: the RETURNING unit is the ONLY free unit", free_pool_ids() == [uid])
result = agent.run_batch_dispatch(reports("woman with a deep cut on the arm"), llm=FakeGemini())
check_redispatch("batch run (/api/dispatch/run path)", result, uid, "batch")

print("  -- batch bigger than the free pool: one RETURNING + one AVAILABLE unit, 2 cases -> both dispatched")
database.reset_database()
uid = make_returning()
sql("UPDATE ambulances SET status = 'BUSY', current_incident_id = 9999 WHERE id NOT IN (?, ?)", uid, 1 if uid != 1 else 2)
free = free_pool_ids()
age_return(uid, 0.4)
result = agent.run_batch_dispatch(reports("man with chest pain", "broken wrist after a fall"), llm=FakeGemini())
check("2 cases, 2 free units (one RETURNING): both dispatched, no deferral, no preemption",
      len(result["assignments"]) == 2 and not result["deferrals"] and not result["preemptions"]
      and set(planned_unit(result)) == set(free))
database.reset_database()
uid = make_returning()
sql("UPDATE ambulances SET status = 'BUSY', current_incident_id = 9999 WHERE id NOT IN (?, ?)", uid, 1 if uid != 1 else 2)
result = agent.run_batch_dispatch(reports("man with chest pain", "broken wrist after a fall", "sprained ankle"), llm=FakeGemini())
check("3 cases, 2 free units: the lowest priority waits with the fleet-scarcity reason (a TRUE deferral)",
      len(result["assignments"]) == 2 and len(result["deferrals"]) == 1
      and "scarcity" in result["deferrals"][0]["reason"].lower())
check("the deferred one is NOT because of the RETURNING unit: that unit was assigned", uid in planned_unit(result))

# D2: urgent, typed text ---------------------------------------------------
database.reset_database()
uid = make_returning()
others_busy(uid)
age_return(uid, 0.5)
result = main.urgent_incident(main.UrgentIncident(raw_text="man with chest pain and sweating", lat=-1.2990, lon=36.8200))
check("urgent (typed): triaged ESI 2 as typed at the given point", result["incidents"][0]["esi_level"] == 2
      and result["incidents"][0]["lat"] == -1.2990)
check_redispatch("POST /api/incidents/urgent with typed text", result, uid, "urgent-text")

print("  -- urgent, typed text, no coordinates (central Nairobi default)")
database.reset_database()
uid = make_returning()
others_busy(uid)
age_return(uid, 0.5)
result = main.urgent_incident(main.UrgentIncident(raw_text="broken wrist after a fall"))
check("default location used and the RETURNING unit dispatched without deferral",
      result["incidents"][0]["lat"] == main.URGENT_DEFAULT_LAT and planned_unit(result) == [uid] and not result["deferrals"])

# D3: urgent, blank text = one random incident -----------------------------
GENERATED = {"report_id": "RND-01", "area": "Upper Hill", "intended_esi": 4, "generator": "fallback",
             "raw_text": "child with a fever and a cough", "lat": -1.2975, "lon": 36.8180}
incident_generator.generate_random_reports = lambda count=1, seed=None, use_gemini=True: [dict(GENERATED)]
database.reset_database()
uid = make_returning()
others_busy(uid)
age_return(uid, 0.5)
result = main.urgent_incident(main.UrgentIncident())
check("blank urgent: the generated incident is planned (source + generated returned)",
      result["generated"]["ref"] == "RND-01" and result["generated"]["location_picked"] is False
      and result["incidents"][0]["lat"] == GENERATED["lat"])
check_redispatch("POST /api/incidents/urgent with blank text (random incident)", result, uid, "urgent-random")

print("  -- blank urgent with a map pin")
database.reset_database()
uid = make_returning()
others_busy(uid)
age_return(uid, 0.5)
result = main.urgent_incident(main.UrgentIncident(lat=-1.3100, lon=36.8300))
check("the pin overrides the generated location; RETURNING unit dispatched, no deferral",
      result["generated"]["location_picked"] is True and result["incidents"][0]["lat"] == -1.3100
      and planned_unit(result) == [uid] and not result["deferrals"])

print("  -- ESI 1 arrives, the only free unit is RETURNING: dispatched, NOT a preemption")
database.reset_database()
uid = make_returning()
others_busy(uid)
sql("UPDATE ambulances SET current_esi_level = 5 WHERE id != ?", uid)       # preemptable units exist, but a free unit must win
result = main.urgent_incident(main.UrgentIncident(raw_text="man with chest pain and sweating", lat=-1.2990, lon=36.8200))
check("the RETURNING unit is used before any unit is diverted from a minor case",
      planned_unit(result) == [uid] and not result["preemptions"] and not result["deferrals"])

# D4: unit reaches the base before the plan is approved ---------------------
print("  -- the unit reaches its base while the plan waits for approval")
database.reset_database()
uid = make_returning()
others_busy(uid)
age_return(uid, 0.5)
result = main.urgent_incident(main.UrgentIncident(raw_text="broken wrist after a fall", lat=-1.2990, lon=36.8200))
age_return(uid, 2.0)                                              # the ETA has run out while the operator was deciding
answer, before = run_approval(result["plan_id"])
stored = stored_assignment(result["plan_id"], uid)
check("approval still works (unit became AVAILABLE at base), BUSY on the case, no route_origin",
      unit(uid)["status"] == "BUSY" and return_cols_clear(uid) and not stored.get("route_origin"))
check("its road path starts at the BASE", near(OSRM_CALLS[0][:2], base_of(uid), 1))

# D5: approval straight through executor.py (no main.py involved) -----------
print("  -- approval through executor.execute_dispatch_plan directly (fetch_routes=True)")
database.reset_database()
uid = make_returning()
others_busy(uid)
age_return(uid, 0.5)
result = agent.run_batch_dispatch(reports("broken wrist after a fall"), llm=FakeGemini())
live = tools.live_position(unit(uid))
FETCH_CALLS.clear()
executor.execute_dispatch_plan(result["plan_id"], "APPROVED", "direct", fetch_routes=True)
stored = stored_assignment(result["plan_id"], uid)
origin = stored.get("route_origin")
check("executor alone records route_origin = the live point (atomically with the approval)",
      origin is not None and near((origin["lat"], origin["lon"]), (live["lat"], live["lon"])))
check("executor's own road paths start at route_origin, not at the base",
      bool(FETCH_CALLS) and near(FETCH_CALLS[0][:2], (origin["lat"], origin["lon"]), 1) and not near(FETCH_CALLS[0][:2], base_of(uid), 50)
      and near(stored["route_geometry"][0], (origin["lat"], origin["lon"]), 1))

# D6: rejection --------------------------------------------------------------
print("  -- the operator REJECTS a plan that uses a RETURNING unit")
database.reset_database()
uid = make_returning()
others_busy(uid)
age_return(uid, 0.5)
result = main.urgent_incident(main.UrgentIncident(raw_text="broken wrist after a fall", lat=-1.2990, lon=36.8200))
started = unit(uid)["return_started_at"]
rejected = main.reject_plan(result["plan_id"], None)
check("rejection leaves the unit RETURNING with its leg untouched",
      unit(uid)["status"] == "RETURNING" and unit(uid)["return_started_at"] == started and not return_cols_clear(uid))
check("the alternative plan can still use the RETURNING unit (no false deferral)",
      rejected["new_plan_id"] is not None and planned_unit(rejected["new_plan"]) == [uid] and not rejected["new_plan"]["deferrals"])
answer, before = run_approval(rejected["new_plan_id"])
check("approving the alternative dispatches it from its live point",
      unit(uid)["status"] == "BUSY" and stored_assignment(rejected["new_plan_id"], uid).get("route_origin") is not None)

# ==========================================================================
print("\nE - COMPLETING THE RETURN: tick_returning_units, /arrived_base, the state tick")
database.reset_database()
uid = make_returning()
age_return(uid, 0.5)
check("tick before the ETA: nobody arrives, unit still RETURNING", executor.tick_returning_units() == []
      and unit(uid)["status"] == "RETURNING")
eta = unit(uid)["return_eta_min"]
future = datetime.now(timezone.utc) + timedelta(minutes=eta)
arrived = executor.tick_returning_units(future)
u = unit(uid)
check("tick after the ETA: the unit arrives -> AVAILABLE and the return columns are cleared",
      arrived == [u["unit_code"]] and u["status"] == "AVAILABLE" and return_cols_clear(uid)
      and u["current_incident_id"] is None)
check("tick is idempotent (a second tick changes nothing, one UNIT_RETURNED line)",
      executor.tick_returning_units(future) == []
      and [r[0] for r in rows("SELECT action_type FROM audit_logs")].count("UNIT_RETURNED") == 1)
check("the unit stays at its seeded base position", base_of(uid) == next(
      (a[1], a[2]) for a in database.AMBULANCES if a[0] == u["unit_code"]))

print("  -- /arrived_base")
database.reset_database()
uid = make_returning()
answer = main.arrived_base(uid)
check("/arrived_base on a RETURNING unit -> AVAILABLE, columns cleared, already_available False",
      answer["status"] == "AVAILABLE" and answer["already_available"] is False and unit(uid)["status"] == "AVAILABLE"
      and return_cols_clear(uid))
check("a second /arrived_base is a harmless no-op", main.arrived_base(uid)["already_available"] is True)
iid, uid2 = start_run("man with chest pain")
check("/arrived_base on a unit serving an incident -> 409, nothing changed",
      http_code(lambda: main.arrived_base(uid2)) == 409 and unit(uid2)["status"] == "BUSY")
check("/arrived_base unknown unit -> 404", http_code(lambda: main.arrived_base(999)) == 404)
sql("UPDATE ambulances SET status = 'BUSY', current_incident_id = NULL WHERE id = ?", uid2)
check("legacy repair: BUSY with no incident -> AVAILABLE", main.arrived_base(uid2)["status"] == "AVAILABLE")

print("  -- the state tick (GET /api/state moves expired units to AVAILABLE)")
database.reset_database()
uid = make_returning()
age_return(uid, 3.0)
su = next(a for a in main.get_state()["ambulances"] if a["id"] == uid)
check("GET /api/state after the ETA: AVAILABLE, no live fields", su["status"] == "AVAILABLE" and su["live_lat"] is None
      and unit(uid)["status"] == "AVAILABLE" and return_cols_clear(uid))

print("  -- damaged / incomplete return legs never leave a unit stuck or crash the state")
database.reset_database()
uid = make_returning()
sql("UPDATE ambulances SET return_route_json = 'not json' WHERE id = ?", uid)
su = next(a for a in main.get_state()["ambulances"] if a["id"] == uid)
check("corrupt return_route_json: the state still answers (unit shown at its base, progress 1)",
      su["status"] in ("RETURNING", "AVAILABLE") and (su["status"] == "AVAILABLE" or su["return_progress"] == 1.0))
database.reset_database()
uid = make_returning()
sql("UPDATE ambulances SET return_route_json = NULL, return_eta_min = NULL WHERE id = ?", uid)
arrived = executor.tick_returning_units(datetime.now(timezone.utc) + timedelta(minutes=1))
check("a RETURNING unit with NO usable leg is not stuck forever: the tick brings it home",
      arrived == [unit(uid)["unit_code"]] and unit(uid)["status"] == "AVAILABLE" and return_cols_clear(uid))
database.reset_database()
uid = make_returning()
sql("UPDATE ambulances SET return_eta_min = NULL WHERE id = ?", uid)
age_return_secs = datetime.now(timezone.utc) + timedelta(hours=1)
check("no stored ETA but a valid path: the ETA is estimated from the path length, so the tick still works",
      executor.tick_returning_units(age_return_secs) == [unit(uid)["unit_code"]])

# ==========================================================================
print("\nF - /api/reset puts RETURNING units back to AVAILABLE at base")
database.reset_database()
uid = make_returning()
uid_b = make_returning("sprained ankle")
sql("UPDATE ambulances SET status = 'BUSY', current_incident_id = 9999 WHERE id NOT IN (?, ?)", uid, uid_b)
before = main.get_state()
check("setup: units are RETURNING and BUSY", sum(a["status"] == "RETURNING" for a in before["ambulances"]) >= 1
      and any(a["status"] == "BUSY" for a in before["ambulances"]))
answer = main.reset(None, None)
state = main.get_state()
seed = {a[0]: (a[1], a[2]) for a in database.AMBULANCES}
check("reset: all 18 units AVAILABLE at their seeded base, no incident", answer["status"] == "reset"
      and len(state["ambulances"]) == 18 and all(a["status"] == "AVAILABLE" and a["current_incident_id"] is None
                                                  and (a["lat"], a["lon"]) == seed[a["unit_code"]] for a in state["ambulances"]))
check("reset: every return column is NULL and every live field is null",
      all(return_cols_clear(a["id"]) for a in state["ambulances"])
      and all(a["live_lat"] is None and a["return_route"] is None for a in state["ambulances"]))
check("reset: no incidents, no routes, no waiting plans", not state["incidents"] and not state["active_routes"] and not state["waiting_plans"])
check("reset: all 18 are in the free pool; no leftover audit", len(free_pool_ids()) == 18
      and not rows("SELECT 1 FROM audit_logs WHERE action_type = 'UNIT_RETURNED'"))
check("after reset a RETURNING cycle works again", make_returning() is not None)

# ==========================================================================
print("\nG - MIGRATION of an older ambulances table (CHECK without RETURNING)")
real_path = database.DB_PATH
old_path = Path(_TMP.name) / "old_ambulances.db"
conn = sqlite3.connect(old_path)
conn.executescript("""
CREATE TABLE ambulances (
    id INTEGER PRIMARY KEY AUTOINCREMENT, unit_code TEXT UNIQUE NOT NULL,
    status TEXT NOT NULL DEFAULT 'AVAILABLE' CHECK (status IN ('AVAILABLE', 'BUSY')),
    current_incident_id INTEGER NULL, current_esi_level INTEGER NULL CHECK (current_esi_level BETWEEN 1 AND 5),
    target_hospital_id INTEGER NULL, lat REAL NOT NULL, lon REAL NOT NULL);
INSERT INTO ambulances (unit_code, status, current_incident_id, current_esi_level, target_hospital_id, lat, lon)
    VALUES ('AMB-01', 'BUSY', 7, 2, 3, -1.2965, 36.81);
INSERT INTO ambulances (unit_code, lat, lon) VALUES ('AMB-02', -1.2965, 36.87);
""")
conn.commit()
conn.close()
database.DB_PATH = old_path
try:
    database.setup_database()
    database.setup_database()
    migrated = {r["unit_code"]: dict(r) for r in database.get_connection().execute("SELECT * FROM ambulances")}
    check("both old units survive with their data (BUSY unit keeps incident 7 / ESI 2 / hospital 3)",
          migrated["AMB-01"]["status"] == "BUSY" and migrated["AMB-01"]["current_incident_id"] == 7
          and migrated["AMB-01"]["current_esi_level"] == 2 and migrated["AMB-01"]["target_hospital_id"] == 3
          and migrated["AMB-02"]["status"] == "AVAILABLE")
    check("the new return columns exist and are NULL", all(migrated["AMB-01"][c] is None for c in
                                                            ("return_route_json", "return_started_at", "return_eta_min")))
    conn = database.get_connection()
    try:
        with conn:
            conn.execute("UPDATE ambulances SET status = 'RETURNING' WHERE unit_code = 'AMB-02'")
        accepted = True
    except sqlite3.IntegrityError:
        accepted = False
    try:
        with conn:
            conn.execute("UPDATE ambulances SET status = 'FLYING' WHERE unit_code = 'AMB-02'")
        junk = False
    except sqlite3.IntegrityError:
        junk = True
    conn.close()
    check("RETURNING is now accepted, any other status is still rejected", accepted and junk)
finally:
    database.DB_PATH = real_path

# ==========================================================================
print(f"\n{PASSED} passed, {FAILED} failed")
if FAILED:
    print("FAILED: see the [FAIL] lines above.")
    raise SystemExit(1)
print("SUCCESS: the RETURNING lifecycle works end to end.")
