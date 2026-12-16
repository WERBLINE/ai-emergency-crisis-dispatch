"""
test_reject_replan.py - self-test of "reject a plan => a new alternative plan is ALWAYS proposed".

    python backend\\test_reject_replan.py

Needs NO Gemini key, NO internet and NO running server. It uses a temporary database (never data/emergency.db),
a fake Gemini that answers the triage call, and a straight-line travel-time matrix instead of OSRM
(backend/osrm_client.py is not used). The real agent.py / executor.py / main.reject_plan() code runs.
Packages that are not installed (langgraph, pydantic, fastapi, qrcode...) are replaced by tiny stand-ins ONLY
when the import fails, so on your PC the real libraries are used.

Case 1  STANDARD        plan = medical incidents + a prank call. Reject -> new plan for the medical ones, avoiding the
                        rejected unit/hospital pairings; the prank call stays FILTERED (esi NULL, filter_reason kept).
Case 2  HUMAN OVERRIDE  plan = ONLY a filtered prank call (0 PENDING). Reject (+ operator note) -> the call is reset
                        FILTERED -> PENDING (filter_reason cleared), Gemini is forced to classify it ESI 1-5, a unit and
                        a hospital are allocated, a new WAITING_FOR_APPROVAL plan + QR is saved, HUMAN_OVERRIDE_REPLAN
                        is logged and new_plan_id is returned.
Case 3  FAILURE         Gemini down during an override: the plan stays rejected and the call stays FILTERED (atomic).
Case 4  FULL CYCLE      FILTERED -> reject (forced medical, ESI 1-5, forced_medical_override=True) -> reject AGAIN (neutral
                        Gemini triage, force_medical=False, override cleared) -> back to FILTERED (esi NULL, NONE,
                        NEUTRAL_RETRIAGE_FILTERED), and the cycle can be repeated. Also: the neutral triage may keep
                        the call medical (re-allocated avoiding the rejected pairing), and Gemini failing mid-way.
Case 1b NOTE            standard medical plan rejected WITH an operator note -> neutral Gemini triage (the note can flag a
                        prank or change severity); without a note no Gemini call is made (Case 1).
"""

import importlib
import json
import math
import os
import re
import sys
import tempfile
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


# --------------------------------------------------------------------------
# Stand-ins for packages that may be missing (used only when the import fails)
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
# Fakes: Gemini triage + OSRM travel times
# --------------------------------------------------------------------------

def _fake_matrix(origins, destinations):
    """Minutes by straight-line distance at 40 km/h (real OSRM is not used)."""
    def minutes(a, b):
        dy, dx = (a[0] - b[0]) * 111.0, (a[1] - b[1]) * 111.0 * math.cos(math.radians(a[0]))
        return round(math.hypot(dx, dy) / 40 * 60 + 0.5, 1)
    return [[minutes(o, d) for d in destinations] for o in origins]


tools.compute_travel_matrix = _fake_matrix


class FakeGemini:
    """Answers the batched triage call. A text containing 'PRANK' is flagged as a prank, unless the system prompt carries
    the HUMAN OVERRIDE addendum (then a real level is given). stubborn=True flags it once even in override mode."""

    def __init__(self, stubborn=False, fail=False, neutral_medical=False):
        self.calls, self.stubborn, self.fail, self.override_calls = [], stubborn, fail, 0
        self.neutral_medical = neutral_medical      # in NEUTRAL mode never flag a prank (the call is judged medical)

    def with_structured_output(self, schema):
        outer = self

        class _Chain:
            def invoke(self, messages):
                if outer.fail:
                    raise RuntimeError("Gemini is down")
                system, human = messages[0].content, messages[1].content
                override = "HUMAN OVERRIDE MODE" in system
                outer.calls.append({"override": override, "human": human})
                outer.override_calls += override
                items = json.loads(human[human.index("[{"): human.rindex("}]") + 2])
                results = []
                for it in items:
                    text = it["report"]
                    flagged = "PRANK" in text and (not override or (outer.stubborn and outer.override_calls == 1))
                    if outer.neutral_medical and not override:
                        flagged = False
                    if not override and "NOTE-SAYS-PRANK" in human:     # the operator note tells Gemini it is a prank
                        flagged = True
                    esi = 5 if flagged else (3 if "PRANK" in text else (2 if "chest" in text else 4))
                    tag = re.search(r"\[ESI([1-5])\]", text)           # explicit level for mixed-acuity batches
                    if tag and not flagged:
                        esi = int(tag.group(1))
                    if not override and "NOTE-SAYS-SEVERE" in human and not flagged:
                        esi = 1
                    results.append(agent.TriageResult(
                        ref=it["ref"], esi_level=esi, requires_icu=esi <= 2,
                        clinical_summary="Clinical assessment from the fake triage model.",
                        is_prank_or_non_medical=flagged,
                        prank_reason="The report describes no medical problem." if flagged else None))
                return agent.TriageBatch(results=results)
        return _Chain()


def reports(*texts):
    spots = [(-1.3011, 36.8072), (-1.3069, 36.8347), (-1.3065, 36.8257), (-1.2967, 36.8728)]
    return [{"report_id": f"R{i + 1:02d}", "raw_text": t, "lat": spots[i][0], "lon": spots[i][1]}
            for i, t in enumerate(texts)]


def reset():
    database.reset_database()


def rows(sql, *p):
    return agent.database.get_connection().execute(sql, p).fetchall()


def incident(i):
    return dict(rows("SELECT * FROM incidents WHERE id = ?", i)[0])


def audit_types(plan_id=None):
    sql = "SELECT action_type FROM audit_logs" + (" WHERE plan_id = ?" if plan_id else "")
    return [r[0] for r in rows(sql, *([plan_id] if plan_id else []))]


PASSED, FAILED = 0, 0


def check(label, ok):
    global PASSED, FAILED
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}")
    PASSED += bool(ok)
    FAILED += not ok


def reject(plan_id, note=""):
    return main.reject_plan(plan_id, main.Decision(operator_note=note))


# --------------------------------------------------------------------------
# Case 1: standard
# --------------------------------------------------------------------------

print("CASE 1 - STANDARD: plan with PENDING medical incidents + a prank call")
reset()
gem = FakeGemini()
plan = agent.run_batch_dispatch(reports("chest pain, sweating, arm pain", "PRANK send me shawarma", "sprained ankle"), llm=gem)
pid = plan["plan_id"]
ids = {t["ref"]: t["incident_id"] for t in plan["triage"]}
check("original plan has 2 dispatches and 1 filtered call", len(plan["assignments"]) == 2 and len(plan["filtered_calls"]) == 1)
check("prank call is stored FILTERED with esi_level NULL", incident(ids["R02"])["status"] == "FILTERED" and incident(ids["R02"])["esi_level"] is None)
old = {a["incident_ref"]: a for a in plan["assignments"]}

answer = reject(pid)
new_id = answer["new_plan_id"]
check("reject returns a new_plan_id", bool(new_id) and new_id != pid)
check("answer says it is NOT a human override", answer["human_override"] is False and answer["replan_error"] is None)
check("old plan is REJECTED, new plan WAITING_FOR_APPROVAL",
      rows("SELECT status FROM dispatch_plans WHERE plan_id=?", pid)[0][0] == "REJECTED"
      and rows("SELECT status FROM dispatch_plans WHERE plan_id=?", new_id)[0][0] == "WAITING_FOR_APPROVAL")
new_data = json.loads(rows("SELECT plan_json FROM dispatch_plans WHERE plan_id=?", new_id)[0][0])
new = {a["incident_id"]: a for a in new_data["assignments"]}
check("new plan covers exactly the 2 PENDING medical incidents", set(new) == {ids["R01"], ids["R03"]})
check("ESI 2 (R01) keeps EXACTLY its rejected unit and hospital (never diversified)",
      new[ids["R01"]]["ambulance_id"] == old["R01"]["ambulance_id"]
      and new[ids["R01"]]["hospital_id"] == old["R01"]["hospital_id"]
      and new[ids["R01"]]["eta_to_incident_min"] == old["R01"]["eta_to_incident_min"])
check("ESI 4 (R03) avoids its rejected unit AND hospital pairing",
      new[ids["R03"]]["ambulance_id"] != old["R03"]["ambulance_id"]
      and new[ids["R03"]]["hospital_id"] != old["R03"]["hospital_id"])
check("changes lists ONLY the ESI 4 case: the unchanged ESI 2 case is absent",
      len(answer["new_plan"]["changes"]) == 1 and answer["new_plan"]["changes"][0].startswith(f"#{ids['R03']}:")
      and not any(c.startswith(f"#{ids['R01']}:") for c in answer["new_plan"]["changes"]))
check("ESI 2 case still goes to an ICU Level 5/6 hospital",
      rows("SELECT has_icu, level FROM hospitals WHERE id=?", new[ids["R01"]]["hospital_id"])[0][0] == 1)
check("prank call stays FILTERED (esi NULL, reason kept) and is not in the new plan",
      incident(ids["R02"])["status"] == "FILTERED" and incident(ids["R02"])["esi_level"] is None
      and incident(ids["R02"])["filter_reason"] and not new_data["filtered_calls"])
check("no Gemini call and no HUMAN_OVERRIDE_REPLAN in the standard case",
      len(gem.calls) == 1 and "HUMAN_OVERRIDE_REPLAN" not in audit_types())
check("audit has PLAN_REJECTED, ALTERNATIVE_PLAN_PROPOSED and the original INCIDENT_FILTERED",
      {"PLAN_REJECTED", "ALTERNATIVE_PLAN_PROPOSED", "INCIDENT_FILTERED"} <= set(audit_types()))
check("old plan view links to the alternative", main._plan_view(main._load_plan(pid))["alternative_plan_id"] == new_id)


# --------------------------------------------------------------------------
# Case 2: human override
# --------------------------------------------------------------------------

print("\nCASE 2 - HUMAN OVERRIDE: plan with ONLY a filtered prank call (0 PENDING)")
reset()
gem = FakeGemini()
plan = agent.run_batch_dispatch(reports("PRANK my friend says send an ambulance lol"), llm=gem)
pid = plan["plan_id"]
iid = plan["triage"][0]["incident_id"]
check("plan holds only the filtered call (no dispatch, no deferral)",
      plan["assignments"] == [] and plan["deferrals"] == [] and len(plan["filtered_calls"]) == 1)
check("call is FILTERED with esi_level NULL and a filter_reason",
      incident(iid)["status"] == "FILTERED" and incident(iid)["esi_level"] is None and incident(iid)["filter_reason"])
check("nothing is PENDING", rows("SELECT COUNT(*) FROM incidents WHERE status='PENDING'")[0][0] == 0)

stubborn = FakeGemini(stubborn=True)                   # flags the call as a prank once, even in override mode
agent_get_llm = agent._get_llm
agent._get_llm = lambda: stubborn
try:
    answer = reject(pid, "Caller sounded breathless, treat as real")
finally:
    agent._get_llm = agent_get_llm
new_id = answer["new_plan_id"]
check("reject returns a new_plan_id although 0 incidents were PENDING", bool(new_id) and answer["replan_error"] is None)
check("answer flags human_override = true", answer["human_override"] is True)
check("Gemini was run in force_medical mode and was asked again after a stubborn prank flag", stubborn.override_calls == 2)
check("operator note reached Gemini as context", "Caller sounded breathless" in stubborn.calls[-1]["human"])
row = incident(iid)
check("call reset FILTERED -> PENDING with filter_reason cleared", row["status"] == "PENDING" and row["filter_reason"] is None)
check("call has a real ESI level 1-5 (never NONE)", row["esi_level"] in (1, 2, 3, 4, 5))
new_data = json.loads(rows("SELECT plan_json FROM dispatch_plans WHERE plan_id=?", new_id)[0][0])
inc = new_data["incidents"][0]
check("new plan: is_prank_or_non_medical = False, esi 1-5, no filtered calls",
      inc["is_prank_or_non_medical"] is False and 1 <= inc["esi_level"] <= 5 and new_data["filtered_calls"] == [])
check("new plan allocates an available ambulance and a valid hospital",
      len(new_data["assignments"]) == 1 and new_data["assignments"][0]["ambulance_id"] and new_data["assignments"][0]["hospital_id"])
check("new plan is WAITING_FOR_APPROVAL with a QR code and an approval URL",
      rows("SELECT status FROM dispatch_plans WHERE plan_id=?", new_id)[0][0] == "WAITING_FOR_APPROVAL"
      and answer["new_plan"]["qr_base64"] and new_id in answer["new_plan"]["approval_url"])
check("audit log has HUMAN_OVERRIDE_REPLAN (with the note), PLAN_REJECTED, ALTERNATIVE_PLAN_PROPOSED",
      {"HUMAN_OVERRIDE_REPLAN", "PLAN_REJECTED", "ALTERNATIVE_PLAN_PROPOSED"} <= set(audit_types())
      and "Caller sounded breathless" in rows("SELECT details FROM audit_logs WHERE action_type='HUMAN_OVERRIDE_REPLAN'")[0][0])
view_old, view_new = main._plan_view(main._load_plan(pid)), main._plan_view(main._load_plan(new_id))
check("old plan links to the new one; the new one says it replaces the old and flags human_override",
      view_old["alternative_plan_id"] == new_id and view_new["replaces_plan_id"] == pid
      and view_new["incidents"][0]["human_override"] is True)
check("the new plan can be approved: unit BUSY, incident ASSIGNED",
      executor.execute_dispatch_plan(new_id, "APPROVED", fetch_routes=False)["status"] == "APPROVED"
      and incident(iid)["status"] == "ASSIGNED"
      and rows("SELECT status FROM ambulances WHERE id=?", new_data["assignments"][0]["ambulance_id"])[0][0] == "BUSY")

print("\nCASE 2b - HUMAN OVERRIDE with two filtered calls and no operator note")
reset()
plan = agent.run_batch_dispatch(reports("PRANK one", "PRANK two"), llm=FakeGemini())
agent._get_llm = lambda: FakeGemini()
try:
    answer = reject(plan["plan_id"])
finally:
    agent._get_llm = agent_get_llm
nd = json.loads(rows("SELECT plan_json FROM dispatch_plans WHERE plan_id=?", answer["new_plan_id"])[0][0])
check("both calls reset to PENDING and planned", answer["new_plan_id"] and len(nd["assignments"]) == 2
      and rows("SELECT COUNT(*) FROM incidents WHERE status='PENDING'")[0][0] == 2)
check("each gets its own HUMAN_OVERRIDE_REPLAN line", audit_types().count("HUMAN_OVERRIDE_REPLAN") == 2)


# --------------------------------------------------------------------------
# Case 3: failure must not change anything
# --------------------------------------------------------------------------

print("\nCASE 3 - FAILURE: Gemini is down during a human override")
reset()
plan = agent.run_batch_dispatch(reports("PRANK joke call"), llm=FakeGemini())
iid = plan["triage"][0]["incident_id"]
agent._get_llm = lambda: FakeGemini(fail=True)
try:
    answer = reject(plan["plan_id"])
finally:
    agent._get_llm = agent_get_llm
check("no new plan, replan_error explains why", answer["new_plan_id"] is None and "Gemini" in (answer["replan_error"] or ""))
check("the rejection itself is kept", rows("SELECT status FROM dispatch_plans WHERE plan_id=?", plan["plan_id"])[0][0] == "REJECTED")
check("the call is still FILTERED with esi NULL and its reason (nothing half-done)",
      incident(iid)["status"] == "FILTERED" and incident(iid)["esi_level"] is None and incident(iid)["filter_reason"])
check("failure is logged and no override was recorded",
      "ALTERNATIVE_PLAN_FAILED" in audit_types() and "HUMAN_OVERRIDE_REPLAN" not in audit_types())


# --------------------------------------------------------------------------
# Case 1b: standard plan rejected WITH a note -> neutral Gemini triage
# --------------------------------------------------------------------------

print("\nCASE 1b - STANDARD plan rejected WITH an operator note: neutral fresh triage")
reset()
plan = agent.run_batch_dispatch(reports("chest pain, sweating, arm pain", "sprained ankle"), llm=FakeGemini())
pid = plan["plan_id"]
ids = {t["ref"]: t["incident_id"] for t in plan["triage"]}
old = {a["incident_ref"]: a for a in plan["assignments"]}
neutral = FakeGemini()
agent._get_llm = lambda: neutral
try:
    answer = reject(pid, "NOTE-SAYS-SEVERE: patient collapsed")
finally:
    agent._get_llm = agent_get_llm
new_id = answer["new_plan_id"]
check("a note triggers ONE neutral Gemini call (force_medical=False) that received the note",
      len(neutral.calls) == 1 and neutral.calls[0]["override"] is False and "NOTE-SAYS-SEVERE" in neutral.calls[0]["human"])
check("answer: neutral_retriage true, human_override false, forced_medical_override false",
      answer["neutral_retriage"] is True and answer["human_override"] is False and answer["forced_medical_override"] is False
      and answer["retriage_trigger"] == "operator_note")
check("severity was adjusted by the neutral triage (stored ESI changed to 1)",
      incident(ids["R01"])["esi_level"] == 1 and incident(ids["R02"])["esi_level"] == 1)
nd = json.loads(rows("SELECT plan_json FROM dispatch_plans WHERE plan_id=?", new_id)[0][0])
unbiased = agent._Allocator(nd["incidents"]).run()["assignments"]       # the same allocation with NO rejection history
check("new plan has forced_medical_override False; both cases are now ESI 1, so they get the unbiased fastest assignment",
      nd["forced_medical_override"] is False and len(nd["assignments"]) == 2
      and [(a["ambulance_id"], a["hospital_id"]) for a in nd["assignments"]]
      == [(a["ambulance_id"], a["hospital_id"]) for a in unbiased])
check("no override audit line", "HUMAN_OVERRIDE_REPLAN" not in audit_types())

reset()
plan = agent.run_batch_dispatch(reports("chest pain, sweating, arm pain", "sprained ankle"), llm=FakeGemini())
ids = {t["ref"]: t["incident_id"] for t in plan["triage"]}
agent._get_llm = lambda: FakeGemini()
try:
    answer = reject(plan["plan_id"], "NOTE-SAYS-PRANK: both were a hoax")
finally:
    agent._get_llm = agent_get_llm
check("the note let the operator flag a prank: both calls are FILTERED again (esi NULL), plan has 0 dispatches",
      all(incident(i)["status"] == "FILTERED" and incident(i)["esi_level"] is None and incident(i)["filter_reason"] for i in ids.values())
      and json.loads(rows("SELECT plan_json FROM dispatch_plans WHERE plan_id=?", answer["new_plan_id"])[0][0])["assignments"] == [])
check("NEUTRAL_RETRIAGE_FILTERED logged once per call", audit_types().count("NEUTRAL_RETRIAGE_FILTERED") == 2)


# --------------------------------------------------------------------------
# Case 4: the full reversible cycle
# --------------------------------------------------------------------------

print("\nCASE 4 - FULL CYCLE: FILTERED -> reject (ESI 1-5) -> reject again (neutral) -> FILTERED -> ...")
reset()
plan = agent.run_batch_dispatch(reports("PRANK my friend says send an ambulance lol"), llm=FakeGemini())
p1, iid = plan["plan_id"], plan["triage"][0]["incident_id"]
check("start: FILTERED, esi NULL", incident(iid)["status"] == "FILTERED" and incident(iid)["esi_level"] is None)
check("the plan is not itself a forced override", main._plan_view(main._load_plan(p1))["forced_medical_override"] is False)

g2 = FakeGemini()
agent._get_llm = lambda: g2
try:
    a1 = reject(p1, "maybe real")
finally:
    agent._get_llm = agent_get_llm
p2 = a1["new_plan_id"]
d2 = json.loads(rows("SELECT plan_json FROM dispatch_plans WHERE plan_id=?", p2)[0][0])
check("1st rejection -> forced medical: Gemini in override mode, call PENDING with ESI 1-5",
      g2.calls[-1]["override"] is True and incident(iid)["status"] == "PENDING" and incident(iid)["esi_level"] in (1, 2, 3, 4, 5)
      and incident(iid)["filter_reason"] is None)
check("new plan stores forced_medical_override True (also in the plan view and the answer)",
      d2["forced_medical_override"] is True and a1["forced_medical_override"] is True and a1["neutral_retriage"] is False
      and main._plan_view(main._load_plan(p2))["forced_medical_override"] is True and a1["human_override"] is True)
check("override plan has a unit and a hospital and the audit line HUMAN_OVERRIDE_REPLAN",
      len(d2["assignments"]) == 1 and "HUMAN_OVERRIDE_REPLAN" in audit_types())
amb2, hosp2 = d2["assignments"][0]["ambulance_id"], d2["assignments"][0]["hospital_id"]

g3 = FakeGemini()
agent._get_llm = lambda: g3
try:
    a2 = reject(p2, "oops, accidental click - it really is a PRANK")
finally:
    agent._get_llm = agent_get_llm
p3 = a2["new_plan_id"]
d3 = json.loads(rows("SELECT plan_json FROM dispatch_plans WHERE plan_id=?", p3)[0][0])
check("2nd rejection -> ONE neutral Gemini call: force_medical=False, with the operator note",
      len(g3.calls) == 1 and g3.calls[0]["override"] is False and "accidental click" in g3.calls[0]["human"])
check("call is back to FILTERED: esi NULL, requires_icu 0, filter_reason set, no unit/hospital held",
      incident(iid)["status"] == "FILTERED" and incident(iid)["esi_level"] is None and incident(iid)["requires_icu"] == 0
      and incident(iid)["filter_reason"] and incident(iid)["assigned_ambulance_id"] is None)
check("new plan: forced_medical_override False, NONE call in filtered_calls, no dispatch, is_prank flag true",
      d3["forced_medical_override"] is False and len(d3["filtered_calls"]) == 1 and d3["assignments"] == []
      and d3["incidents"][0]["is_prank_or_non_medical"] is True and d3["incidents"][0]["esi_level"] is None)
check("answer: neutral_retriage true, not forced, filtered_incident_ids lists the call",
      a2["neutral_retriage"] is True and a2["forced_medical_override"] is False and a2["human_override"] is False
      and a2["filtered_incident_ids"] == [iid] and a2["retriage_trigger"] == "override_revoked")
check("NEUTRAL_RETRIAGE_FILTERED logged (with the note); the ambulance never moved",
      "NEUTRAL_RETRIAGE_FILTERED" in audit_types(p3)
      and "accidental click" in rows("SELECT details FROM audit_logs WHERE action_type='NEUTRAL_RETRIAGE_FILTERED'")[0][0]
      and rows("SELECT status FROM ambulances WHERE id=?", amb2)[0][0] == "AVAILABLE")
check("no duplicate incident was created and nothing is PENDING", rows("SELECT COUNT(*) FROM incidents")[0][0] == 1
      and rows("SELECT COUNT(*) FROM incidents WHERE status='PENDING'")[0][0] == 0)
check("the chain is linked: p1 -> p2 -> p3", main._plan_view(main._load_plan(p1))["alternative_plan_id"] == p2
      and main._plan_view(main._load_plan(p2))["alternative_plan_id"] == p3
      and main._plan_view(main._load_plan(p3))["replaces_plan_id"] == p2)

# the cycle repeats: reject the new prank-only plan again -> forced medical again
agent._get_llm = lambda: FakeGemini()
try:
    a3 = reject(p3)
finally:
    agent._get_llm = agent_get_llm
p4 = a3["new_plan_id"]
check("cycle repeats: rejecting the FILTERED plan again forces ESI 1-5 again (override flag back to True)",
      a3["forced_medical_override"] is True and incident(iid)["status"] == "PENDING" and incident(iid)["esi_level"] in (1, 2, 3, 4, 5))

# neutral triage that keeps the call MEDICAL: re-allocated, avoiding the rejected pairing
g5 = FakeGemini(neutral_medical=True)
agent._get_llm = lambda: g5
try:
    a4 = reject(p4)
finally:
    agent._get_llm = agent_get_llm
p5 = a4["new_plan_id"]
d4 = json.loads(rows("SELECT plan_json FROM dispatch_plans WHERE plan_id=?", p4)[0][0])
d5 = json.loads(rows("SELECT plan_json FROM dispatch_plans WHERE plan_id=?", p5)[0][0])
check("neutral triage judged it medical: stays PENDING with a real ESI, forced flag cleared, nothing filtered",
      incident(iid)["status"] == "PENDING" and incident(iid)["esi_level"] in (1, 2, 3, 4, 5)
      and d5["forced_medical_override"] is False and d5["filtered_calls"] == [] and a4["filtered_incident_ids"] == [])
check("alternative ambulance AND hospital that avoid the rejected pairing",
      d5["assignments"][0]["ambulance_id"] != d4["assignments"][0]["ambulance_id"]
      and d5["assignments"][0]["hospital_id"] != d4["assignments"][0]["hospital_id"])
check("NEUTRAL_RETRIAGE_MEDICAL logged", "NEUTRAL_RETRIAGE_MEDICAL" in audit_types(p5))
check("rejecting a plan that is NOT a forced override and has no note makes NO Gemini call (stored triage reused)",
      (lambda: (setattr(agent, "_get_llm", lambda: (_ for _ in ()).throw(AssertionError("Gemini must not be called"))),
                reject(p5))[1])()["replan_error"] is None)
agent._get_llm = agent_get_llm

print("\nCASE 4b - the FILTERED plan can still be approved, and Gemini failing during the revoke changes nothing")
reset()
plan = agent.run_batch_dispatch(reports("PRANK joke"), llm=FakeGemini())
iid = plan["triage"][0]["incident_id"]
ok = executor.execute_dispatch_plan(plan["plan_id"], "APPROVED", fetch_routes=False)
check("approving a prank-only plan keeps the call FILTERED (esi NULL)", ok["status"] == "APPROVED"
      and incident(iid)["status"] == "FILTERED" and incident(iid)["esi_level"] is None)

reset()
plan = agent.run_batch_dispatch(reports("PRANK joke"), llm=FakeGemini())
iid = plan["triage"][0]["incident_id"]
agent._get_llm = lambda: FakeGemini()
try:
    forced = reject(plan["plan_id"])
finally:
    agent._get_llm = agent_get_llm
agent._get_llm = lambda: FakeGemini(fail=True)
try:
    broken = reject(forced["new_plan_id"])
finally:
    agent._get_llm = agent_get_llm
check("Gemini down during the revoke: no new plan, the forced plan is REJECTED, failure logged",
      broken["new_plan_id"] is None and "Gemini" in (broken["replan_error"] or "")
      and rows("SELECT status FROM dispatch_plans WHERE plan_id=?", forced["new_plan_id"])[0][0] == "REJECTED"
      and "ALTERNATIVE_PLAN_FAILED" in audit_types(forced["new_plan_id"]))
check("nothing half-done: the call keeps the ESI it had (PENDING), no ghost FILTERED row/plan",
      incident(iid)["status"] == "PENDING" and rows("SELECT COUNT(*) FROM incidents")[0][0] == 1)


# --------------------------------------------------------------------------
# Case 5: critical cases are never diversified; the diff lists real changes only
# --------------------------------------------------------------------------

SPOTS = [(-1.3011, 36.8072), (-1.3069, 36.8347), (-1.3065, 36.8257), (-1.2967, 36.8728), (-1.2889, 36.8630),
         (-1.2833, 36.8219), (-1.3190, 36.8270), (-1.2921, 36.8219), (-1.3100, 36.8500), (-1.2700, 36.8100),
         (-1.3300, 36.8800), (-1.2600, 36.8400)]


def mixed(*levels):
    """One report per ESI level, at different places (the [ESIn] tag is read by FakeGemini)."""
    return [{"report_id": f"R{i + 1:02d}", "raw_text": f"patient {i + 1} [ESI{lvl}]", "lat": SPOTS[i][0], "lon": SPOTS[i][1]}
            for i, lvl in enumerate(levels)]


def plan_json(pid):
    return json.loads(rows("SELECT plan_json FROM dispatch_plans WHERE plan_id=?", pid)[0][0])


def nearest_unit_and_icu_hospital(lat, lon):
    """Independent re-computation (own OSRM stand-in call): fastest free unit, closest ICU hospital with a free bed."""
    units, hosps = tools.fetch_available_ambulances(), tools.fetch_hospitals()
    to_patient = {u["id"]: _fake_matrix([(u["lat"], u["lon"])], [(lat, lon)])[0][0] for u in units}
    to_hosp = {h["id"]: _fake_matrix([(lat, lon)], [(h["lat"], h["lon"])])[0][0]
               for h in hosps if h["has_icu"] == 1 and h["level"] >= 5 and h["icu_beds_available"] > 0}
    return min(to_patient, key=to_patient.get), min(to_hosp, key=to_hosp.get)


print("\nCASE 5 - MIXED ACUITY (ESI 1, 2, 3, 3, 4, 5, 5 ...): ESI 1-2 never diversified, changes = real differences only")
reset()
levels = (1, 2, 3, 4, 5, 3, 4, 5, 2, 1, 4, 3)
plan = agent.run_batch_dispatch(mixed(*levels), llm=FakeGemini())
pid = plan["plan_id"]
by_ref = {t["ref"]: t for t in plan["triage"]}
old = {a["incident_ref"]: a for a in plan["assignments"]}
critical = [r for r, t in by_ref.items() if t["esi_level"] in (1, 2)]
lower = [r for r, t in by_ref.items() if t["esi_level"] in (3, 4, 5)]
check("12 incidents, all dispatched in the first plan", len(old) == 12 and plan["deferrals"] == [])

answer = reject(pid)
new_id = answer["new_plan_id"]
nd = plan_json(new_id)
ids = {r: t["incident_id"] for r, t in by_ref.items()}
new = {a["incident_id"]: a for a in nd["assignments"]}
changes = answer["new_plan"]["changes"]
check("alternative plan covers all 12 incidents", len(new) == 12 and answer["replan_error"] is None)
check("EVERY ESI 1-2 case keeps the same unit, hospital and ETAs as the rejected plan",
      all((new[ids[r]]["ambulance_id"], new[ids[r]]["hospital_id"], new[ids[r]]["eta_to_incident_min"],
           new[ids[r]]["eta_to_hospital_min"])
          == (old[r]["ambulance_id"], old[r]["hospital_id"], old[r]["eta_to_incident_min"], old[r]["eta_to_hospital_min"])
          for r in critical))
check("EVERY ESI 3-5 case got a different unit AND a different hospital (diversified)",
      all(new[ids[r]]["ambulance_id"] != old[r]["ambulance_id"] and new[ids[r]]["hospital_id"] != old[r]["hospital_id"]
          for r in lower))
check("changes has one line per changed (ESI 3-5) case and NO line for any ESI 1-2 case",
      len(changes) == len(lower) and not any(c.startswith(f"#{ids[r]}:") for r in critical for c in changes)
      and all(any(c.startswith(f"#{ids[r]}:") for c in changes) for r in lower))
check("not a blind full reassignment: fewer changes than incidents", 0 < len(changes) < len(new))
check("response schema keys are unchanged",
      {"plan_id", "replaces_plan_id", "changes", "neutral_retriage", "forced_medical_override", "assignments", "deferrals"}
      <= set(answer["new_plan"]) and answer["new_plan"]["replaces_plan_id"] == pid)

# a second rejection keeps protecting the critical cases (history now holds two rejected plans)
answer2 = reject(new_id)
nd2 = plan_json(answer2["new_plan_id"])
new2 = {a["incident_id"]: a for a in nd2["assignments"]}
check("2nd rejection: ESI 1-2 STILL on their original unit and hospital",
      all((new2[ids[r]]["ambulance_id"], new2[ids[r]]["hospital_id"]) == (old[r]["ambulance_id"], old[r]["hospital_id"])
          for r in critical))
check("2nd rejection: changes still never mention an ESI 1-2 case",
      not any(c.startswith(f"#{ids[r]}:") for r in critical for c in answer2["new_plan"]["changes"]))

print("\nCASE 5b - a single ESI 1 case is the fastest unit + closest ICU hospital, and rejecting changes nothing")
reset()
plan = agent.run_batch_dispatch(mixed(1), llm=FakeGemini())
t = plan["triage"][0]
want_unit, want_hosp = nearest_unit_and_icu_hospital(SPOTS[0][0], SPOTS[0][1])
a0 = plan["assignments"][0]
check("original plan: nearest unit and closest ICU hospital", (a0["ambulance_id"], a0["hospital_id"]) == (want_unit, want_hosp))
answer = reject(plan["plan_id"])
a1 = plan_json(answer["new_plan_id"])["assignments"][0]
check("after rejection: same nearest unit and closest ICU hospital", (a1["ambulance_id"], a1["hospital_id"]) == (want_unit, want_hosp))
check("a new plan is still proposed, with an EMPTY changes list", answer["new_plan_id"] and answer["new_plan"]["changes"] == [])
check("audit log says no assignment differs",
      any("No assignment differs" in r[0] for r in rows("SELECT details FROM audit_logs WHERE action_type='ALTERNATIVE_PLAN_PROPOSED'")))

print("\nCASE 5c - the nearest ICU hospital runs out of beds before the rejection: ESI 2 falls back to the NEXT-closest ICU hospital")
reset()
plan = agent.run_batch_dispatch(mixed(2), llm=FakeGemini())
first_hosp = plan["assignments"][0]["hospital_id"]
iid = plan["triage"][0]["incident_id"]
conn = database.get_connection()
conn.execute("UPDATE hospitals SET icu_beds_available = 0 WHERE id = ?", (first_hosp,))
conn.commit()
want_unit, want_hosp = nearest_unit_and_icu_hospital(SPOTS[0][0], SPOTS[0][1])      # now excludes the full hospital
answer = reject(plan["plan_id"])
a1 = plan_json(answer["new_plan_id"])["assignments"][0]
check("ESI 2 moves to the next-closest hospital that has an ICU bed (resources really changed)",
      a1["hospital_id"] == want_hosp != first_hosp and a1["ambulance_id"] == want_unit)
check("that real change IS listed in changes", len(answer["new_plan"]["changes"]) == 1
      and answer["new_plan"]["changes"][0].startswith(f"#{iid}:") and "hospital changed" in answer["new_plan"]["changes"][0])
check("the chosen hospital is ICU-capable (Level 5/6)",
      rows("SELECT has_icu, level FROM hospitals WHERE id=?", a1["hospital_id"])[0][0] == 1
      and rows("SELECT level FROM hospitals WHERE id=?", a1["hospital_id"])[0][0] >= 5)

print("\nCASE 5d - neutral re-triage raises an ESI 4 case to ESI 1: the new level protects it from diversification")
reset()
plan = agent.run_batch_dispatch(mixed(4, 4), llm=FakeGemini())
answer_gem = FakeGemini()
agent._get_llm = lambda: answer_gem
try:
    answer = reject(plan["plan_id"], "NOTE-SAYS-SEVERE: both collapsed")
finally:
    agent._get_llm = agent_get_llm
nd = plan_json(answer["new_plan_id"])
unbiased = agent._Allocator(nd["incidents"]).run()["assignments"]
check("both are ESI 1 now and get the unbiased fastest assignment (neutral_retriage flow intact)",
      answer["neutral_retriage"] is True and [i["esi_level"] for i in nd["incidents"]] == [1, 1]
      and [(a["ambulance_id"], a["hospital_id"]) for a in nd["assignments"]]
      == [(a["ambulance_id"], a["hospital_id"]) for a in unbiased])

print(f"\n{PASSED} passed, {FAILED} failed")
reset()
_TMP.cleanup()
if FAILED:
    raise SystemExit(1)
print("SUCCESS: reject -> alternative plan works: standard, human override, neutral re-triage and the full reversible cycle.")
