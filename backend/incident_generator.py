"""
incident_generator.py - live, Gemini-written Nairobi emergency reports (ESI 1 to ESI 5).

Used by POST /api/dispatch/run?count=N and POST /api/incidents/random. It only WRITES report text and a
place. It never decides an ESI level for the system: the reports go through the same Gemini triage ->
OSRM allocation -> human approval path as every other report, so the triage agent must classify each one
from the raw text alone (no "[ESI 2]" tags or severity words are put into the caller text).

How it works
  1. The module picks a severity mix for N reports (1 <= N <= 30) covering ESI 1 to ESI 5.
  2. ONE Gemini call (structured output, same client and GEMINI_API_KEY as agent.py) writes all N
     reports: realistic 999 caller messages in Kenyan English with occasional Swahili, set in real
     Nairobi neighbourhoods inside the map sector.
  3. Every report is validated (text, coordinates inside the sector, no severity tags). Any report
     that is missing or invalid is replaced from the local templates below.
  4. If the Gemini call fails, times out, or GEMINI_API_KEY is missing, the WHOLE batch comes from the
     local templates, so the simulation never crashes during a live demo.

Each report has the keys main.py / agent.py already use: report_id ("INC-01".."INC-30"), raw_text, area,
lat, lon. Two extra keys are added: "intended_esi" (the level the text was written for; agent.py ignores
it, the API returns it so the operator can compare it with the level the triage chose) and "generator"
("gemini" or "fallback").

Prank / non-medical calls (about 3 to 4 percent of reports)
  Batches of 1 to 4 reports are always 100 percent genuine medical emergencies (ESI 1 to 5). In batches of
  5 to 30, every slot has a 4 percent (PRANK_PROBABILITY) chance of being a prank, capped at ONE prank per
  batch, so the real average rate is about 3 to 4 percent and a batch is never flooded. A prank slot has
  "intended_esi": None. It is written like every other report (Gemini, or the local PRANK_TEMPLATES) with NO
  tag of any kind in raw_text ("[PRANK]", "[FILTERED]", "[NONE]", "[ESI ..]"): agent.py's triage must
  recognise it from the words alone and classify it as FILTERED (level NONE).

Locations stay inside the dashboard's map sector (SECTOR_BOUNDS in frontend/js/index.js,
[[-1.3250, 36.7950], [-1.2720, 36.8850]]) with a safety margin, because the map cannot be
dragged outside it: a pin outside the sector would exist in the database but never be seen.
Coordinates are approximate simulation points; OSRM snaps them to the nearest road.

Check it from the project root (uses Gemini if GEMINI_API_KEY is set, otherwise the fallback):
    python backend/incident_generator.py
"""

import logging
import random
import re
import threading

from pydantic import BaseModel, Field

# Keep every generated point (jitter included) inside the map sector, with a margin.
LAT_MIN, LAT_MAX = -1.3230, -1.2740
LON_MIN, LON_MAX = 36.7970, 36.8830
JITTER_DEG = 0.0008          # about 90 m, so two pins never land on exactly the same spot

MAX_COUNT = 30
PRANK_MIN_COUNT = 5          # batches smaller than this never contain a prank / non-medical call
PRANK_PROBABILITY = 0.04     # per slot, for batches of PRANK_MIN_COUNT..MAX_COUNT reports
MAX_PRANKS_PER_BATCH = 1     # hard cap, so a batch is never flooded
GEMINI_TIMEOUT_S = 45        # hard limit for the single batch call; after it the local templates take over
MAX_TEXT_CHARS = 600         # far below agent.MAX_REPORT_CHARS (2000)

log = logging.getLogger("uvicorn.error")

# Intended severity mix for 10 reports: 2 x ESI 1, 2 x ESI 2, 3 x ESI 3, 2 x ESI 4, 1 x ESI 5.
# Heavy enough on critical cases to push the 18-unit fleet towards deferral. Larger batches repeat it
# block by block, so every batch of 5 or more reports contains all five levels.
_MIX = (1, 1, 2, 2, 3, 3, 3, 4, 4, 5)

# What each level means, given to Gemini as a writing brief (the words never go into the caller text).
_LEVEL_BRIEF = {
    1: "ESI 1 - critical, immediately life-threatening (not breathing, no pulse, unresponsive, airway blocked, massive bleeding, severe allergic reaction)",
    2: "ESI 2 - emergent, high risk (chest pain, stroke signs, serious head injury, poisoning, heavy pregnancy bleeding, major burns, severe asthma)",
    3: "ESI 3 - urgent, stable but needs several resources (broken limb, deep wound, abdominal pain with fever, dehydrated child)",
    4: "ESI 4 - semi-urgent, needs one simple resource (sprain, small cut needing stitches, minor burn)",
    5: "ESI 5 - minor, non-urgent (mild cold, medicine refill, small graze, mild headache)",
}

# Writing brief for a prank / non-medical slot (given to Gemini only; none of these words go into the caller text).
_PRANK_BRIEF = (
    "NON-MEDICAL / PRANK CALL - nobody is sick or injured and no ambulance is needed. Write a realistic, varied "
    "Kenyan prank or wrong-number call to 999, in Kenyan English, Swahili or Sheng, for example: ordering nyama "
    "choma or chapati as if calling a restaurant, asking for M-Pesa airtime or a Fuliza loan, asking the operator "
    "to play a song or give a shout-out on the radio, a caller whose phone battery is dying with no injury or "
    "emergency, or an accidental pocket-dial with background chatter and music. Pick ONE idea and do not reuse "
    "the examples word for word. Do NOT mention any medical problem, and do NOT label it as a prank"
)

# Offline prank / non-medical call texts. {where} is replaced by the location phrase, like TEMPLATES.
# No tags and no severity words: the triage agent must spot these from the wording alone.
PRANK_TEMPLATES = [
    "Hello? Naomba nyama choma nusu kilo na kachumbari {where}, na uniletee haraka, nina njaa sana",
    "Niaje bro, nataka chapati sita na maharagwe {where}, mnapeleka delivery? Nitalipa na M-Pesa",
    "Hi, can you load me airtime of 100 bob on M-Pesa? My phone is {where} and I am stuck with no credit",
    "Sasa afande, naomba Fuliza ya 500 tu, nitakulipa Ijumaa, niko {where}",
    "Mambo? Please play 'Utawala' for my girlfriend Mercy on the radio, we are {where}, tell her Brian says hi",
    "Hello, my phone battery is at 2 percent {where}, I am okay and nobody is hurt, just wanted to test if this line works",
    "(muffled music and people laughing) ... eh bana nipee dakika ... hello? ... sorry, nimebonyeza kwa bahati mbaya mfukoni {where}",
    "Hallo hallo, mko na ugali na sukuma wiki leo? Niko {where} na nimechoka kupika, tuma tu mtu aniletee",
    "Habari, naulizia hii ni number ya Kenya Power? Kuna stima imepotea kwangu {where} tangu jana, hakuna mtu amejeruhiwa",
    "Wasee, mko free? Nimebet game ya Gor Mahia leo, mnaweza niambia score? Niko {where} na simu haina bundles",
    "Sema Sheng, wacha niulize tu, mnauza pizza? Tuko vijana kama sita {where} na tunataka kula, hakuna shida yoyote hapa",
]

# (area, "where" phrase used inside the report, lat, lon)
LOCATIONS = [
    ("CBD - Tom Mboya Street", "on Tom Mboya Street in the CBD", -1.2833, 36.8280),
    ("CBD - Landhies Road", "on Landhies Road near the railway", -1.2890, 36.8330),
    ("Uhuru Park", "next to Uhuru Park along Kenyatta Avenue", -1.2900, 36.8140),
    ("Upper Hill - Community", "in Upper Hill near Community roundabout", -1.2985, 36.8170),
    ("Upper Hill - Ragati Road", "on Ragati Road, Upper Hill", -1.3000, 36.8110),
    ("Ngong Road - KNH stretch", "on Ngong Road near Kenyatta National Hospital", -1.2995, 36.8040),
    ("Kilimani - Argwings Kodhek", "on Argwings Kodhek Road in Kilimani", -1.2915, 36.7990),
    ("Ngara", "in Ngara near the footbridge", -1.2755, 36.8250),
    ("Pangani", "along Thika Road at Pangani", -1.2755, 36.8330),
    ("Kariokor", "at Kariokor market", -1.2790, 36.8390),
    ("Gikomba", "inside Gikomba market", -1.2850, 36.8400),
    ("Eastleigh - 1st Avenue", "on 1st Avenue, Eastleigh", -1.2755, 36.8470),
    ("Jogoo Road - Maringo", "on Jogoo Road near Maringo", -1.2930, 36.8540),
    ("Bahati", "in Bahati estate", -1.2895, 36.8610),
    ("Makadara", "on Jogoo Road at Makadara", -1.2955, 36.8650),
    ("Buruburu Phase 1", "in Buruburu Phase 1", -1.2860, 36.8790),
    ("Industrial Area - Enterprise Road", "on Enterprise Road, Industrial Area", -1.3060, 36.8470),
    ("Industrial Area - Lunga Lunga", "on Lunga Lunga Road, Industrial Area", -1.3095, 36.8480),
    ("South B", "in South B near the shopping centre", -1.3090, 36.8353),
    ("Mombasa Road - Bellevue", "on Mombasa Road near Bellevue", -1.3220, 36.8350),
    ("South C", "in South C near Mugoya", -1.3205, 36.8240),
    ("Nairobi West", "in Nairobi West near the roundabout", -1.3100, 36.8180),
    ("Madaraka", "in Madaraka estate", -1.3060, 36.8130),
    ("Nyayo Stadium", "outside Nyayo Stadium on Lang'ata Road", -1.3040, 36.8250),
    ("Lang'ata Road - Wilson", "on Lang'ata Road near Wilson Airport", -1.3190, 36.8150),
    ("Highrise - Mbagathi Way", "on Mbagathi Way near Highrise", -1.3120, 36.8030),
    ("Ngong Road - Adams Arcade", "on Ngong Road near Adams Arcade", -1.3010, 36.7990),
    ("Kilimani - Yaya Centre", "near Yaya Centre in Kilimani", -1.2935, 36.7995),
    ("Westlands edge - Museum Hill", "at Museum Hill roundabout", -1.2745, 36.8150),
    ("Mater Hospital - South B", "on Mombasa Road near Mater Hospital", -1.3070, 36.8300),
]

# Fallback report texts by intended ESI. {where} is replaced by the location phrase. A few are in
# Swahili on purpose: the triage prompt is written for English, Swahili, Sheng and mixes.
# Local fallback only: these are used when the Gemini call fails, times out or has no API key (and to
# replace any single report Gemini returns badly). The live path is the Gemini batch call below.
TEMPLATES = {
    1: [
        "Man collapsed {where}, not breathing and no pulse, bystanders doing chest compressions, please come fast",
        "Boda boda rider hit by a matatu {where}, unconscious, heavy bleeding from the head, breathing is noisy and gurgling",
        "Mtoto wa miaka 3 amemeza kitu {where}, hawezi kupumua, ameanza kubadilika rangi kuwa blue, tafadhali haraka!",
        "Woman with a severe allergic reaction after eating groundnuts {where}, face and tongue swollen, wheezing, cannot speak",
        "Stabbed in the chest during a robbery {where}, gasping for air, bleeding a lot, getting pale and drowsy",
        "Construction worker touched a live wire {where}, fell, not responding and not breathing",
        "Pedestrian knocked down by a speeding lorry {where}, not responding, blood pooling under him, one leg badly crushed",
        "Elderly woman suddenly fell {where}, unresponsive, lips turning blue, family says she has stopped breathing",
    ],
    2: [
        "Man about 55 with crushing chest pain {where}, sweating heavily, pain spreading down the left arm",
        "Woman suddenly cannot lift her right arm, face drooping and speech slurred {where}, it started 20 minutes ago",
        "Pregnant woman, around 7 months, heavy vaginal bleeding {where}, dizzy and very weak",
        "Toddler drank kerosene from a soda bottle {where}, coughing, vomiting and getting sleepy",
        "Gas cooker exploded {where}, young man with burns on both arms and chest, screaming in pain",
        "Worker fell from scaffolding about 4 metres {where}, confused, vomiting, cannot remember what happened",
        "Student having a severe asthma attack {where}, cannot finish a sentence, inhaler is not helping, lips slightly blue",
        "Diabetic man found sweating and talking nonsense {where}, barely responds when called, took insulin but skipped lunch",
    ],
    3: [
        "Boda rider fell off his bike {where}, left leg is bent at a wrong angle, very painful but fully conscious and talking",
        "Man with sharp stomach pain and fever for two days {where}, vomiting, cannot stand up straight",
        "Deep cut on the forearm from broken glass {where}, bleeding slowed with a cloth but the wound is wide and deep",
        "Baby of 18 months with fever of 39.5, vomiting and not feeding well since last night {where}",
        "Elderly man with watery diarrhoea for three days {where}, very weak, dizzy when he stands, hardly drinking",
        "Woman fell down the stairs {where}, severe pain in the wrist and ankle, both swollen, cannot put weight on the foot",
        "Mtu amepigwa na jiwe kichwani {where}, anatoka damu kidogo, anaongea vizuri lakini analalamika kizunguzungu",
        "Pregnant woman at 8 months with strong abdominal pains every few minutes {where}, water has not broken, talking normally",
    ],
    4: [
        "Footballer twisted his ankle {where}, swollen and painful but can walk a few steps",
        "Small cut on the hand while cutting vegetables {where}, bleeding has stopped, may need stitches",
        "Child fell from a swing {where}, bruised elbow, moves the arm fine, was crying but is playing again",
        "Woman burned her hand with hot cooking oil {where}, one small blister, wants it checked",
        "Man with lower back pain after lifting a heavy sack {where}, can walk, no numbness in the legs",
        "Dust in the eye since morning {where}, red and watery, vision is okay",
        "Mama ana maumivu ya mkono baada ya kuanguka kwenye matope {where}, anaweza kusogeza vidole",
    ],
    5: [
        "Needs a refill of blood pressure tablets {where}, ran out two days ago, feels completely fine",
        "Running nose and mild cough for three days {where}, no fever, wants to be checked",
        "Small graze on the knee after falling off a bicycle {where}, not bleeding",
        "Mild headache since morning {where}, no vomiting, no other complaints",
        "Itchy rash from mosquito bites on the legs {where}, no swelling of the face and no trouble breathing",
        "Wants a routine dressing change on an old healing wound {where}, no pain and no pus",
        "Mtoto ana mafua kidogo {where}, anacheza kawaida na anakula vizuri",
    ],
}


# --------------------------------------------------------------------------
# Gemini batch call (one structured request for all N reports)
# --------------------------------------------------------------------------

class _GeneratedReport(BaseModel):
    slot: int = Field(description="The slot number this report was written for, copied exactly from the brief")
    area: str = Field(description="Short place label, for example 'South B' or 'Ngong Road - KNH stretch'")
    raw_text: str = Field(description="The caller's message exactly as spoken or typed to the 999 operator")
    lat: float = Field(description="Latitude of the incident, a decimal number inside the allowed bounds")
    lon: float = Field(description="Longitude of the incident, a decimal number inside the allowed bounds")


class _GeneratedBatch(BaseModel):
    reports: list[_GeneratedReport] = Field(description="Exactly one report per slot")


_SYSTEM_PROMPT = """\
You write realistic, varied simulated 999 emergency caller messages for a Nairobi, Kenya ambulance \
dispatch training simulator. You only write the CALLER'S WORDS. You never triage.

Style:
- Natural Kenyan English as a real caller would type or say it: panicked, short, sometimes incomplete or \
slightly misspelled, with occasional everyday Swahili words or phrases (matatu, boda boda, mzee, mama, \
mtoto, tafadhali, haraka). A few reports may be mostly Swahili.
- Each message is 1 to 3 sentences, 8 to 45 words, and states what happened, the patient's condition \
(age or gender when natural) and the place.
- Every report must be different: vary the cause (road crash, fall, cooking accident, illness, assault, \
workplace injury, pregnancy, child, elderly, chronic illness...), the wording, and the neighbourhood.
- Use real Nairobi places: Upper Hill, Nairobi West, South B, South C, Makadara, Industrial Area, Eastleigh, \
Ngong Road, Lang'ata Road, Madaraka, Highrise, CBD, Kilimani, Ngara, Pangani, Gikomba, Jogoo Road, \
Buruburu, Mombasa Road, Mbagathi Way and similar. Spread the reports over different places.
- Put the location inside the message, and give lat/lon for it inside the allowed bounds.

Non-medical slots:
- A slot marked NON-MEDICAL / PRANK CALL is NOT an emergency. Write the caller's words only: a believable \
Kenyan prank, wrong-number or accidental call in Kenyan English, Swahili or Sheng (for example ordering nyama \
choma or chapati, asking for M-Pesa airtime or a loan, a radio song shout-out, a dying phone battery with no \
injury, or a pocket-dial with background chatter). Nobody is hurt or sick in it. Keep it 1 to 3 sentences and \
still mention a Nairobi place and give lat/lon inside the allowed bounds.
- NEVER write "[PRANK]", "[FILTERED]", "[NONE]", "prank", "filtered", "non-medical" or any label or tag in the \
caller text. It must read exactly like a real caller; the dispatcher's own system will work out what it is.

Severity:
- Each slot has a target severity. Write the case so that a trained triage nurse would reach that level \
from the described facts alone.
- NEVER write the words "ESI", "triage level", "severity", "critical", "priority 1" or any [tag], label or \
number that states the severity. The severity must show only through the medical facts described.
- Do not give instructions to the dispatcher beyond what a panicked caller would say ("please come fast").
- Return exactly one report per slot, with its slot number copied exactly."""


def _build_prompt(levels: list[int | None]) -> str:
    """`levels` holds an ESI level 1-5 per slot, or None for a prank / non-medical slot."""
    slots = "\n".join(f"- slot {i}: {_PRANK_BRIEF if level is None else _LEVEL_BRIEF[level]}"
                      for i, level in enumerate(levels, start=1))
    return (
        f"Write {len(levels)} reports, one for each slot below. The label after each slot is only a brief for you: "
        f"do not copy it, or any severity word, into the caller text.\n{slots}\n\n"
        f"Allowed coordinates: latitude from {LAT_MIN} to {LAT_MAX}, longitude from {LON_MIN} to {LON_MAX}. "
        f"Reference points for orientation (CBD -1.2833,36.8280; Upper Hill -1.2985,36.8170; South B -1.3090,36.8353; "
        f"Eastleigh -1.2755,36.8470; Makadara -1.2955,36.8650; Madaraka -1.3060,36.8130; Highrise -1.3120,36.8030; "
        f"Industrial Area -1.3060,36.8470; Kilimani -1.2915,36.7990). Choose a different spot for each report."
    )


# A severity label leaking into the caller text would let the triage "read the answer", so such text is rejected.
# The same goes for prank labels: "[PRANK]", "[FILTERED]", "[NONE]" (or the bare words) must never reach raw_text.
_LEAK = re.compile(
    r"\[\s*(?:esi|prank|filtered|none)\b|\besi\s*[-:]?\s*[1-5]\b|\btriage\b|\bseverity\b|\blevel\s*[1-5]\b"
    r"|\bprank\b|\bfiltered\b|\bnon-?medical\b",
    re.IGNORECASE,
)


def _clean_report(item: _GeneratedReport) -> dict | None:
    """One Gemini report -> {area, raw_text, lat, lon}, or None if it cannot be used."""
    text = " ".join(str(item.raw_text).split())
    if not 15 <= len(text) <= MAX_TEXT_CHARS or _LEAK.search(text):
        return None
    try:
        lat, lon = float(item.lat), float(item.lon)
    except (TypeError, ValueError):
        return None
    if lat != lat or lon != lon:                       # NaN
        return None
    # Nudge nothing but out-of-sector values: those are clamped so the pin is always visible on the map.
    lat = round(min(max(lat, LAT_MIN), LAT_MAX), 5)
    lon = round(min(max(lon, LON_MIN), LON_MAX), 5)
    area = " ".join(str(item.area).split())[:60] or "Nairobi"
    return {"area": area, "raw_text": text, "lat": lat, "lon": lon}


def _call_gemini(prompt: str) -> _GeneratedBatch:
    """ONE structured Gemini call, same client setup as agent.py (GEMINI_API_KEY, GEMINI_MODEL). Raises on any failure.

    The call runs in a daemon thread so that a hung request is abandoned after GEMINI_TIMEOUT_S seconds
    and the fallback can answer instead of freezing the demo.
    """
    import agent                                         # sibling module (backend/ is on sys.path); loads .env
    from langchain_core.messages import HumanMessage, SystemMessage

    llm = agent._get_llm()                               # raises AgentError when GEMINI_API_KEY is missing
    structured = llm.with_structured_output(_GeneratedBatch)
    box: dict = {}

    def work():
        try:
            box["result"] = structured.invoke([SystemMessage(content=_SYSTEM_PROMPT), HumanMessage(content=prompt)])
        except Exception as exc:                          # noqa: BLE001 - reported to the caller below
            box["error"] = exc

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(GEMINI_TIMEOUT_S)
    if thread.is_alive():
        raise TimeoutError(f"Gemini did not answer within {GEMINI_TIMEOUT_S} s")
    if "error" in box:
        raise box["error"]
    result = box.get("result")
    return result if isinstance(result, _GeneratedBatch) else _GeneratedBatch.model_validate(result)


# --------------------------------------------------------------------------
# Procedural fallback (local templates)
# --------------------------------------------------------------------------

def _severity_levels(rng: random.Random, count: int) -> list[int | None]:
    """The intended ESI of each report (None = prank / non-medical call).

    Batches of 5 or more contain every level 1-5 once and the rest follow the weighted mix above (so the
    totals stay critical-heavy). Batches of 1 to 4 are always 100 percent genuine medical cases. For 5 to 30
    reports each slot has a PRANK_PROBABILITY chance of being a prank, capped at MAX_PRANKS_PER_BATCH: the
    prank takes the place of one report whose level appears more than once, so all five levels survive
    whenever the batch has 6 or more reports (a batch of exactly 5 has no spare level to give up).
    """
    levels: list[int | None] = [1, 2, 3, 4, 5] if count >= 5 else []
    while len(levels) < count:
        block = list(_MIX)
        rng.shuffle(block)
        levels.extend(block)
    levels = levels[:count]
    rng.shuffle(levels)

    if count >= PRANK_MIN_COUNT:
        hits = sum(rng.random() < PRANK_PROBABILITY for _ in range(count))
        if min(hits, MAX_PRANKS_PER_BATCH) > 0:
            spare = [i for i, lv in enumerate(levels) if levels.count(lv) > 1]
            levels[rng.choice(spare or range(count))] = None
    return levels


def _draw(rng: random.Random, bag: list, source: list):
    """Take one item from `bag`, refilling it from `source` when empty (no repeats until used up)."""
    if not bag:
        bag.extend(source)
        rng.shuffle(bag)
    return bag.pop()


def _jitter(rng: random.Random, value: float, low: float, high: float) -> float:
    return round(min(max(value + rng.uniform(-JITTER_DEG, JITTER_DEG), low), high), 5)


def _fallback_report(rng: random.Random, level: int | None, places: list, texts: dict) -> dict:
    """Offline report for one slot. level None = prank / non-medical call (PRANK_TEMPLATES)."""
    area, where, lat, lon = _draw(rng, places, LOCATIONS)
    template = _draw(rng, texts[level], PRANK_TEMPLATES if level is None else TEMPLATES[level])
    return {"area": area, "raw_text": template.format(where=where),
            "lat": _jitter(rng, lat, LAT_MIN, LAT_MAX), "lon": _jitter(rng, lon, LON_MIN, LON_MAX)}


# --------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------

def generate_random_reports(count: int = 10, seed: int | None = None, use_gemini: bool = True) -> list[dict]:
    """`count` (1 to 30) new reports: [{report_id, raw_text, area, lat, lon, intended_esi, generator}, ...].

    `intended_esi` is 1-5 for a genuine medical report and None for a prank / non-medical call. Batches under
    5 reports never contain one; larger batches contain at most one (4 percent chance per slot).

    One Gemini call writes the whole batch. Any report Gemini leaves out or writes badly, and the entire
    batch when Gemini fails, times out or has no key, comes from the local templates. This function does
    not raise because of Gemini: only a bad `count` raises ValueError. `seed` makes the severity mix, the
    shuffle and the fallback repeatable (Gemini's own wording is not repeatable). `use_gemini=False`
    forces the fallback (tests, offline demos).
    """
    if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= MAX_COUNT:
        raise ValueError(f"count must be a whole number from 1 to {MAX_COUNT}")
    rng = random.Random(seed)
    levels = _severity_levels(rng, count)                # shuffled: critical and minor cases arrive mixed

    written: dict[int, dict] = {}                        # slot (1-based) -> cleaned Gemini report
    if use_gemini:
        try:
            batch = _call_gemini(_build_prompt(levels))
            for item in batch.reports:
                if 1 <= item.slot <= count and item.slot not in written:
                    cleaned = _clean_report(item)
                    if cleaned:
                        written[item.slot] = cleaned
            if len(written) < count:
                log.warning("Gemini wrote %d of %d reports; the local templates fill the rest", len(written), count)
        except Exception as exc:                          # noqa: BLE001 - the demo must never crash here
            log.warning("Gemini incident generation failed (%s: %s); using the local templates", type(exc).__name__, exc)
            written = {}

    places: list = []
    texts: dict = {level: [] for level in TEMPLATES}
    texts[None] = []                                      # bag for the prank / non-medical templates
    used_texts = {r["raw_text"].lower() for r in written.values()}
    reports = []
    for slot, level in enumerate(levels, start=1):
        report, source = written.get(slot), "gemini"
        if report is None:
            report, source = _fallback_report(rng, level, places, texts), "fallback"
            for _ in range(5):                            # avoid two identical template texts in one batch
                if report["raw_text"].lower() not in used_texts:
                    break
                report = _fallback_report(rng, level, places, texts)
            used_texts.add(report["raw_text"].lower())
        reports.append({
            "report_id": f"INC-{slot:02d}",
            "raw_text": report["raw_text"],
            "area": report["area"],
            "lat": report["lat"],
            "lon": report["lon"],
            "intended_esi": level,
            "generator": source,
        })
    return reports


if __name__ == "__main__":
    # Self-check: fallback sizes, bounds, repeatability, no tags, prank rule; then a live batch if a key exists.
    for place in LOCATIONS:
        assert LAT_MIN <= place[2] <= LAT_MAX and LON_MIN <= place[3] <= LON_MAX, f"outside the sector: {place[0]}"
    for tpl in PRANK_TEMPLATES:                           # prank texts: formattable, long enough, no tags or severity words
        txt = tpl.format(where="on Tom Mboya Street in the CBD")
        assert 15 <= len(txt) <= MAX_TEXT_CHARS and "{" not in txt and not _LEAK.search(txt), tpl
    assert len(set(PRANK_TEMPLATES)) == len(PRANK_TEMPLATES) >= 8

    batch = generate_random_reports(10, seed=7, use_gemini=False)
    assert len(batch) == 10 and batch == generate_random_reports(10, seed=7, use_gemini=False), "seed must repeat the fallback batch"
    KEYS = {"report_id", "raw_text", "area", "lat", "lon", "intended_esi", "generator"}

    RUNS = 4000
    stats = {}                                            # n -> [pranks, slots]
    for n in (1, 2, 3, 4, 5, 6, 10, 20, MAX_COUNT):
        pranks = 0
        for seed in range(RUNS if n >= 5 else 300):
            rs = generate_random_reports(n, seed=seed, use_gemini=False)
            assert [r["report_id"] for r in rs] == [f"INC-{i:02d}" for i in range(1, n + 1)], "ids must be sequential"
            n_pr = sum(r["intended_esi"] is None for r in rs)
            assert n_pr <= MAX_PRANKS_PER_BATCH, "at most one prank per batch"
            if n < PRANK_MIN_COUNT:
                assert n_pr == 0, "small test runs must be 100% genuine"
            pranks += n_pr
            medical = {r["intended_esi"] for r in rs if r["intended_esi"] is not None}
            assert medical <= {1, 2, 3, 4, 5}
            if n >= 6 or (n == 5 and n_pr == 0):
                assert medical == {1, 2, 3, 4, 5}, "all five ESI levels expected"
            for r in rs:
                assert set(r) == KEYS, r
                assert LAT_MIN <= r["lat"] <= LAT_MAX and LON_MIN <= r["lon"] <= LON_MAX, r
                assert 0 < len(r["raw_text"]) < 2000 and "{" not in r["raw_text"] and not _LEAK.search(r["raw_text"]), r
                assert not re.search(r"\[[^\]]*\]", r["raw_text"]), f"no [tags] allowed in raw_text: {r}"
                assert r["generator"] == "fallback"
                if r["intended_esi"] is None:
                    assert any(r["raw_text"].startswith(t.split("{")[0]) for t in PRANK_TEMPLATES), r
        stats[n] = (pranks, (RUNS if n >= 5 else 300) * n)

    print("Prank rate per slot, offline fallback (target about 3-4 percent for batches of 5-30):")
    for n, (pr, slots) in stats.items():
        print(f"  N={n:<2}  {pr:>5} pranks / {slots:>6} slots = {100 * pr / slots:4.2f}%")
    for n in (5, 6, 10):                                  # the sizes a demo actually uses sit in the 3-4 percent band
        rate = stats[n][0] / stats[n][1]
        assert 0.025 <= rate <= 0.045, f"prank rate {rate:.4f} for N={n} is outside ~3-4%"
    for n in (20, MAX_COUNT):                             # the one-per-batch cap makes big batches a little lower
        rate = stats[n][0] / stats[n][1]
        assert 0.015 <= rate <= 0.045, f"prank rate {rate:.4f} for N={n} is unrealistic"
    batches_10 = stats[10][0] / RUNS
    assert 0.25 <= batches_10 <= 0.42, "about 1 batch in 3 of 10 should hold a prank"

    # Gemini prompt wiring: a prank slot gets the prank brief, genuine slots keep their ESI brief.
    prompt = _build_prompt([1, None, 3])
    assert "slot 2: NON-MEDICAL / PRANK CALL" in prompt and "slot 1: ESI 1" in prompt and "slot 3: ESI 3" in prompt
    # Gemini output validation: tags are rejected, plain prank text is accepted.
    for bad in ("[PRANK] niaje naomba chapati hapa Nairobi", "hello [FILTERED] sema", "[NONE] hello there bro now", "[ESI 5] mild headache since morning"):
        assert _clean_report(_GeneratedReport(slot=1, area="CBD", raw_text=bad, lat=-1.28, lon=36.82)) is None, bad
    ok = _clean_report(_GeneratedReport(slot=1, area="CBD", raw_text="Niaje afande, naomba nyama choma nusu kilo CBD", lat=-1.28, lon=36.82))
    assert ok and ok["raw_text"].startswith("Niaje")

    for bad in (0, 31, True, "5", None):
        try:
            generate_random_reports(bad)  # type: ignore[arg-type]
            raise AssertionError(f"count {bad!r} should be rejected")
        except ValueError:
            pass
    print("\nFallback checks passed.\n")

    live = generate_random_reports(10)
    print(f"Live batch: {sum(r['generator'] == 'gemini' for r in live)} of {len(live)} reports written by Gemini "
          f"(the rest, or all, from the local templates)\n")
    for r in live:
        tag = "PRANK" if r["intended_esi"] is None else f"ESI~{r['intended_esi']}"
        print(f"{r['report_id']}  [{r['generator']}] {tag:<6} {r['area']:<34} ({r['lat']}, {r['lon']})\n        {r['raw_text']}")
    print("\nSUCCESS: incident generator is ready.")
