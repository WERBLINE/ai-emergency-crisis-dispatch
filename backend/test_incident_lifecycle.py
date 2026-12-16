"""
test_incident_lifecycle.py - self-test of the incident lifecycle behind the dashboard's live all-incidents board.

    python backend\\test_incident_lifecycle.py

Needs NO Gemini key, NO internet and NO running server. It uses a temporary database (never data/emergency.db),
a fake Gemini for the triage call and a straight-line travel-time matrix instead of OSRM. The real agent.py,
executor.py, database.py and main.py code runs (main.complete_mission / arrived_base / get_state are called
directly). Packages that are not installed are replaced by tiny stand-ins ONLY when the import fails.

In the database the "dispatched" state is called ASSIGNED (PENDING -> ASSIGNED -> COMPLETED); the dashboard shows it
as «موزّع». The cases:

  1  LIFECYCLE      PENDING -> ASSIGNED (plan approved) -> COMPLETED (hand-over): persisted in SQLite, completed_at set
  2  RETURNING NOW  the unit is RETURNING the moment the patient is handed over (not BUSY while driving home) and
                    the very next plan can dispatch it (full RETURNING coverage: test_returning_lifecycle.py)
  3  GET /api/state every incident with status, ESI, unit + hospital (id and name), reasons, completed_at and ref
  4  DEFERRED QUEUE a waiting deferred case is still taken at once (unit stays BUSY on it), the finished one COMPLETED
  5  IDEMPOTENT     a repeated /complete, /arrived_base and a stale incident id change nothing (or answer 409)
  6  MIGRATION      an older database file gains completed_at without losing data; running it twice is harmless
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


# ==========================================================================
print("CASE 1 - PENDING -> ASSIGNED -> COMPLETED is persisted in SQLite")
database.reset_database()
plan = propose("man with chest pain and sweating")
iid = plan["triage"][0]["incident_id"]
check("after triage the incident is PENDING with no unit and no completed_at",
      incident(iid)["status"] == "PENDING" and incident(iid)["assigned_ambulance_id"] is None
      and incident(iid)["completed_at"] is None)
approve(plan["plan_id"])
inc = incident(iid)
uid = inc["assigned_ambulance_id"]
check("after approval it is ASSIGNED (shown as dispatched) to a unit and a hospital",
      inc["status"] == "ASSIGNED" and uid is not None and inc["assigned_hospital_id"] is not None
      and inc["completed_at"] is None)
check("the unit is BUSY on that incident", unit(uid)["status"] == "BUSY" and unit(uid)["current_incident_id"] == iid)
answer = main.complete_mission(uid, main.MissionComplete(incident_id=iid))
inc = incident(iid)
check("hand-over: the incident is COMPLETED in SQLite and completed_at is a UTC timestamp",
      inc["status"] == "COMPLETED" and bool(inc["completed_at"]) and len(inc["completed_at"]) >= 19
      and answer["incident_status"] == "COMPLETED")
check("COMPLETED keeps who served it (unit + hospital stay recorded for the board)",
      inc["assigned_ambulance_id"] == uid and inc["assigned_hospital_id"] is not None)
check("the status is really persisted: a brand-new connection reads COMPLETED",
      rows("SELECT status FROM incidents WHERE id = ?", iid)[0][0] == "COMPLETED")
conn = database.get_connection()
try:
    conn.execute("UPDATE incidents SET status = 'DISPATCHED' WHERE id = ?", (iid,))
    rejected = False
except sqlite3.IntegrityError:
    rejected = True
finally:
    conn.close()
check("the CHECK constraint rejects an unknown status like DISPATCHED (the stored word is ASSIGNED)", rejected)
check("the audit log has one MISSION_COMPLETED line",
      [r[0] for r in rows("SELECT action_type FROM audit_logs")].count("MISSION_COMPLETED") == 1)

# ==========================================================================
print("\nCASE 2 - the unit is RETURNING the moment the patient is handed over, and can be dispatched at once")
check("right after hand-over the unit is RETURNING with no incident (not BUSY while driving home)",
      unit(uid)["status"] == "RETURNING" and unit(uid)["current_incident_id"] is None
      and unit(uid)["current_esi_level"] is None and unit(uid)["target_hospital_id"] is None)
check("the answer says so: status returning_to_base (the map draws the drive) + unit_status RETURNING",
      answer["status"] == "returning_to_base" and answer["unit_status"] == "RETURNING")
conn = database.get_connection()
with conn:     # every OTHER unit is busy: the freed unit is the only one left
    conn.execute("UPDATE ambulances SET status = 'BUSY', current_incident_id = 9999 WHERE id != ?", (uid,))
conn.close()
plan2 = propose("child with a chest infection and fever")
approve(plan2["plan_id"])
iid2 = plan2["triage"][0]["incident_id"]
check("the next plan dispatches exactly that freed unit (it was not locked as BUSY)",
      incident(iid2)["status"] == "ASSIGNED" and incident(iid2)["assigned_ambulance_id"] == uid
      and unit(uid)["status"] == "BUSY" and unit(uid)["current_incident_id"] == iid2)
check("the first incident is still COMPLETED, untouched by the new dispatch", incident(iid)["status"] == "COMPLETED")
check("the late /arrived_base of the OLD drive home now answers 409 and changes nothing (unit is on incident 2)",
      raises_http(409, lambda: main.arrived_base(uid)) and unit(uid)["current_incident_id"] == iid2)

# ==========================================================================
print("\nCASE 3 - GET /api/state lists every incident with what the board needs")
database.reset_database()
plan = propose("man with chest pain", "PRANK please send nyama choma", "broken wrist after a fall")
approve(plan["plan_id"])
ids = [t["incident_id"] for t in plan["triage"]]
by_text = {incident(i)["raw_text"]: i for i in ids}
done_id = by_text["man with chest pain"]
main.complete_mission(incident(done_id)["assigned_ambulance_id"], main.MissionComplete(incident_id=done_id))
state = main.get_state()
listed = {i["id"]: i for i in state["incidents"]}
required = {"id", "raw_text", "lat", "lon", "esi_level", "status", "assigned_ambulance_id", "assigned_hospital_id",
            "assigned_unit_code", "assigned_hospital_name", "deferral_reason", "filter_reason", "completed_at", "ref"}
check("ALL incidents of the session are returned, each with every board field",
      set(listed) == set(ids) and all(required <= set(i) for i in listed.values()))
done, prank, live = listed[done_id], listed[by_text["PRANK please send nyama choma"]], listed[by_text["broken wrist after a fall"]]
check("COMPLETED row: status, ESI, unit code and hospital name, completed_at, original ref",
      done["status"] == "COMPLETED" and done["esi_level"] == 2 and done["assigned_unit_code"].startswith("AMB-")
      and bool(done["assigned_hospital_name"]) and bool(done["completed_at"]) and done["ref"] == "INC-01")
check("ASSIGNED (dispatched) row: unit + hospital named, no completed_at yet, ref INC-03",
      live["status"] == "ASSIGNED" and live["assigned_unit_code"].startswith("AMB-")
      and bool(live["assigned_hospital_name"]) and live["completed_at"] is None and live["ref"] == "INC-03")
check("FILTERED row: no ESI, no unit, no hospital, a filter_reason",
      prank["status"] == "FILTERED" and prank["esi_level"] is None and prank["assigned_unit_code"] is None
      and prank["assigned_hospital_name"] is None and bool(prank["filter_reason"]) and prank["is_prank_or_non_medical"])
plan_b = propose("woman with a deep cut on the arm")
pend = state_of(plan_b["triage"][0]["incident_id"])
check("a PENDING row (plan waiting for approval) has no unit yet and no completed_at",
      pend["status"] == "PENDING" and pend["assigned_unit_code"] is None and pend["completed_at"] is None)

# ==========================================================================
print("\nCASE 4 - a waiting DEFERRED case is still taken at once; the finished one is COMPLETED")
database.reset_database()
plan = propose("man with chest pain")
first = plan["triage"][0]["incident_id"]
approve(plan["plan_id"])
uid = incident(first)["assigned_ambulance_id"]
conn = database.get_connection()
with conn:
    conn.execute("INSERT INTO incidents (raw_text, esi_level, requires_icu, status, deferral_reason, lat, lon) "
                 "VALUES ('twisted ankle on a football pitch', 4, 0, 'DEFERRED', 'No free unit.', -1.2950, 36.8250)")
conn.close()
waiting = rows("SELECT id FROM incidents WHERE status = 'DEFERRED'")[0][0]
reply = main.complete_mission(uid, main.MissionComplete(incident_id=first))
check("the finished incident is COMPLETED with completed_at",
      incident(first)["status"] == "COMPLETED" and bool(incident(first)["completed_at"]))
check("the deferred incident is ASSIGNED to the same unit straight from the hospital (reassigned)",
      reply["status"] == "reassigned" and incident(waiting)["status"] == "ASSIGNED"
      and incident(waiting)["assigned_ambulance_id"] == uid)
check("that unit is BUSY on the deferred case (it is working, so it is NOT freed)",
      unit(uid)["status"] == "BUSY" and unit(uid)["current_incident_id"] == waiting)
check("the deferral reason is cleared once it is dispatched; the AUTO- plan does not rename the ref",
      incident(waiting)["deferral_reason"] is None and state_of(first)["ref"] == "INC-01"
      and state_of(waiting)["ref"] is None)

# ==========================================================================
print("\nCASE 5 - repeated and stale calls change nothing")
database.reset_database()
plan = propose("man with chest pain")
first = plan["triage"][0]["incident_id"]
approve(plan["plan_id"])
uid = incident(first)["assigned_ambulance_id"]
main.complete_mission(uid, main.MissionComplete(incident_id=first))
stamp = incident(first)["completed_at"]
again = main.complete_mission(uid, main.MissionComplete(incident_id=first))
check("a second /complete answers already_completed (unit still RETURNING) and keeps status + completed_at",
      again.get("already_completed") is True and incident(first)["status"] == "COMPLETED"
      and incident(first)["completed_at"] == stamp and unit(uid)["status"] == "RETURNING")
check("only ONE MISSION_COMPLETED audit line exists",
      [r[0] for r in rows("SELECT action_type FROM audit_logs")].count("MISSION_COMPLETED") == 1)
arrived = main.arrived_base(uid)
check("/arrived_base brings the RETURNING unit home: AVAILABLE, return columns cleared",
      arrived["already_available"] is False and unit(uid)["status"] == "AVAILABLE"
      and unit(uid)["return_route_json"] is None)
check("a second /arrived_base on the now AVAILABLE unit is a harmless no-op",
      main.arrived_base(uid)["already_available"] is True and unit(uid)["status"] == "AVAILABLE")
plan_c = propose("woman with a deep cut on the arm")
approve(plan_c["plan_id"])
second = plan_c["triage"][0]["incident_id"]
uid2 = incident(second)["assigned_ambulance_id"]
check("a stale /complete (the unit now serves ANOTHER incident) answers 409 and changes nothing",
      raises_http(409, lambda: main.complete_mission(uid2, main.MissionComplete(incident_id=first)))
      and incident(second)["status"] == "ASSIGNED" and unit(uid2)["status"] == "BUSY")

# ==========================================================================
print("\nCASE 6 - an older database file gains completed_at (no data loss, safe to repeat)")
old_path = Path(_TMP.name) / "old.db"
conn = sqlite3.connect(old_path)
conn.executescript("""
CREATE TABLE incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT, raw_text TEXT NOT NULL,
    esi_level INTEGER NULL CHECK (esi_level BETWEEN 1 AND 5),
    requires_icu INTEGER NOT NULL DEFAULT 0 CHECK (requires_icu IN (0, 1)),
    status TEXT NOT NULL DEFAULT 'PENDING'
           CHECK (status IN ('PENDING', 'ASSIGNED', 'DEFERRED', 'COMPLETED', 'FILTERED')),
    assigned_ambulance_id INTEGER NULL, assigned_hospital_id INTEGER NULL,
    deferral_reason TEXT NULL, filter_reason TEXT NULL, lat REAL NOT NULL, lon REAL NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
INSERT INTO incidents (raw_text, esi_level, status, lat, lon) VALUES ('old finished case', 3, 'COMPLETED', -1.29, 36.82);
INSERT INTO incidents (raw_text, esi_level, status, lat, lon) VALUES ('old waiting case', 4, 'DEFERRED', -1.30, 36.83);
""")
conn.commit()
conn.close()
real_path = database.DB_PATH
database.DB_PATH = old_path
try:
    database.setup_database()
    database.setup_database()                     # twice: must not fail or duplicate anything
    old_rows = [dict(r) for r in rows("SELECT * FROM incidents ORDER BY id")]
    cols = [r[1] for r in rows("PRAGMA table_info(incidents)")]
finally:
    database.DB_PATH = real_path
check("completed_at was added exactly once", cols.count("completed_at") == 1)
check("old rows survive unchanged (ids, texts, COMPLETED / DEFERRED) with completed_at NULL",
      [(r["id"], r["raw_text"], r["status"], r["completed_at"]) for r in old_rows]
      == [(1, "old finished case", "COMPLETED", None), (2, "old waiting case", "DEFERRED", None)])
check("a fresh database has the column from the start", "completed_at" in [r[1] for r in rows("PRAGMA table_info(incidents)")])

print(f"\n{PASSED} passed, {FAILED} failed")
database.reset_database()
_TMP.cleanup()
if FAILED:
    raise SystemExit(1)
print("SUCCESS: PENDING -> ASSIGNED -> COMPLETED is persisted and a unit is RETURNING (still dispatchable) right after hand-over.")
