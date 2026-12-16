# Vanguard Knights

**AI-Powered Emergency Medical Dispatch & Crisis Management System (Nairobi Sector)**
Competition entry for **RoboCraft 2.0.0**

Vanguard Knights turns unstructured emergency reports into a triaged, explainable dispatch plan for **18 ambulances** and **6 hospitals**. Google Gemini reads the reports, deterministic code allocates units and hospitals, and a human operator approves each proposed plan from a phone by scanning a QR code.

> **Simulation only.** This is a competition prototype. It is not a medical device and must not be used for real dispatch decisions.

## Contents

- [Overview](#overview)
- [Key Clinical and Engineering Innovations](#key-clinical-and-engineering-innovations)
- [Architecture](#architecture)
- [Dashboard and Pages](#dashboard-and-pages)
- [Repository Structure](#repository-structure)
- [Quick Start](#quick-start)
- [Judge Demo Flow](#judge-demo-flow)
- [Automated Verification Tests](#automated-verification-tests)
- [Data Governance and Ethical Limitations](#data-governance-and-ethical-limitations)

## Overview

During a surge, dispatchers must judge urgency, find the nearest unit and check hospital capacity at the same time. Vanguard Knights splits that work into clear responsibilities:

| Responsibility | Handled by |
|---|---|
| Understanding free-text reports (English, Arabic, Swahili/Sheng) | Google Gemini, with structured output |
| Choosing ambulances and hospitals | Deterministic Python rules and OSRM driving times |
| Authorising a proposed plan | A human operator |
| Recording what happened and why | SQLite audit log |

**Stack:** Python, FastAPI, LangGraph, Gemini, SQLite, OSRM, Leaflet and plain HTML/CSS/JavaScript.

## Key Clinical and Engineering Innovations

### Triage

- **One batched Gemini call** classifies a whole set of reports with the Emergency Severity Index (**ESI 1-5**), adapted for text reports that carry no vital signs.
- **Context-aware reading.** A person who is not breathing is critical; a phone battery that is "dead" is not.
- **Prank and non-medical filtering.** Such calls are marked `FILTERED` with a `NONE` badge. They receive no unit and are never counted as `DEFERRED`.

### Deterministic allocation

- **Real road travel times** from OSRM decide which unit and hospital are used.
- **ICU bed-aware routing.** ESI 1-2 and `requires_icu` patients go only to Level 5/6 hospitals that have an ICU and a free ICU bed.
- **Explained scarcity.** Every case left waiting carries a written reason.

### Preemption

When no unit is free, an incoming **ESI 1** case can divert a unit that is serving a minor case: **ESI 5 first, then ESI 4**, choosing the shortest drive to the new patient. The interrupted incident returns to `DEFERRED` with a written reason. Units serving ESI 1-3 patients are never diverted, and ESI 2-5 cases do not preempt.

### Human governance and replanning

- **Approval gate.** A proposed plan waits as `WAITING_FOR_APPROVAL`. Only one plan can wait at a time.
- **Rejection produces an alternative** (`ALTERNATIVE_PLAN_PROPOSED`) whenever there is still something to plan.
- **Critical-patient protection.** ESI 1-2 cases keep the fastest unit and nearest eligible ICU hospital. Unit and hospital diversification applies only to ESI 3-5.
- **Reversible override.** Rejecting a prank-only plan re-triages its calls as medical. Rejecting that forced plan, or rejecting a medical plan with an operator note, triggers a neutral re-triage.

### Live fleet lifecycle

```text
AVAILABLE ──dispatch──> BUSY ──hospital handover──> RETURNING ──arrival──> AVAILABLE
                         ▲                              │
                         └──────── re-dispatch ─────────┘
```

- A returning unit can be dispatched mid-route, with its ETA measured from its live position.
- At handover, a unit can immediately take the highest-acuity `DEFERRED` case it is able to serve. These `AUTO-` dispatches are logged and **do not pass through the approval gate**.

## Architecture

```text
   Emergency reports (typed or generated)
                    │
                    ▼
┌──────────────────────────────────────────────────────────────┐
│                  FastAPI  (backend/main.py)                  │
│                                                              │
│   LangGraph agent                                            │
│   ┌──────────────┐   ┌──────────────┐   ┌─────────────────┐  │
│   │ 1. triage    │──>│ 2. allocation│──>│ 3. approval_gate│  │
│   │ ESI 1-5 and  │   │ fixed rules, │   │ save plan, make │  │
│   │ prank filter │   │ ICU beds     │   │ QR code, stop   │  │
│   └──────┬───────┘   └──────┬───────┘   └────────┬────────┘  │
└──────────┼──────────────────┼────────────────────┼───────────┘
           ▼                  ▼                    ▼
     Google Gemini     OSRM (local first,    Operator's phone
                        public fallback)     Approve / Reject
                                                   │
                        ┌──────────────────────────┘
                        ▼
          executor.py: validated, atomic transactions
                        │
                        ▼
          SQLite: fleet, beds, incidents, plans, audit log
                        │
                        ▼
          Command map, After-Action Report, analytics
```

| Node | What it does |
|---|---|
| `triage` | Calls Gemini (`GEMINI_MODEL`) and validates the answer against the Pydantic `TriageBatch` schema |
| `allocation` | Uses OSRM `/table/v1/driving` times and fixed rules; no LLM involvement |
| `approval_gate` | Saves the plan, creates a local PNG QR code for `/approval.html?plan_id=...` and stops |

Road paths come from OSRM `/route/v1/driving` and are cached in `data/osrm_roads.json`. The server at `OSRM_URL` is tried first, then `router.project-osrm.org`.

## Dashboard and Pages

### Command Map (`/` or `/index.html`)

| Area | Contents |
|---|---|
| Toolbar | `Dispatch Agent (N)`, `Generate Incidents` slider (1-30), `After-Action Report`, `📈 Comparative Analytics`, `Refresh`, `OSRM Route Test`, `Reset`, `⏱ Speed: 1x / 6x` (simulation speed) |
| Map | Leaflet map of the hospitals, ambulances and routes |
| Alerts HUD | `Critical Resource & Triage Alerts` |
| Panels | `Fleet & Clinical Legend`, `Current Plan & Approval QR`, `All Active Incidents`, `Operations Copilot`, `Urgent Surge Trigger` |

The **Operations Copilot** (`POST /api/chat`) sends Gemini a snapshot of the live database with each question and instructs it to answer from that data.

### Mobile Approval (`/approval.html?plan_id=...`)

Shows triage summaries, ESI tags, unit and hospital assignments, preemption alerts, deferrals, filtered calls and, for alternative plans, a collapsible list of changes. The operator can add a note, then choose `Approve and Dispatch Units` or `Reject Plan`.

### Comparative Analytics (`/analytics.html`)

- Live SVG charts of incident volume with average ETA, and ESI 1-5 distribution. No chart CDN is used.
- A **Traditional Manual Dispatch vs. Smart AI Dispatch** comparison. The manual side is descriptive only: the project has no measured manual-dispatch baseline, so no performance figure is claimed.
- Auto-refresh every 10 seconds, with print / save as PDF.

Interactive API documentation is available at `/docs`.

## Repository Structure

```text
vanguard-knights-ems-dispatch/
├── backend/
│   ├── agent.py                     # LangGraph workflow: triage, allocation, QR gate, replanning
│   ├── analytics.py                 # Time-series aggregation for the analytics charts
│   ├── database.py                  # SQLite schema, hospital and ambulance seed data, reset
│   ├── executor.py                  # Atomic transactions, safety validation, lifecycle, audit log
│   ├── incident_generator.py        # Gemini multi-language incident generator with local fallback
│   ├── main.py                      # FastAPI REST API, route attachment, static frontend host
│   ├── osrm_client.py               # OSRM table and route client, fallback and disk cache
│   ├── tools.py                     # Fleet and hospital queries, live position of returning units
│   ├── test_incident_lifecycle.py   # Incident and approval lifecycle tests
│   ├── test_reject_replan.py        # Rejection, ESI 1-2 protection and human-override tests
│   └── test_returning_lifecycle.py  # Handover, auto-queue and returning unit tests
├── frontend/
│   ├── index.html                   # Command dashboard
│   ├── approval.html                # Mobile Human-in-the-Loop review and approval
│   ├── analytics.html               # Comparative and time-series analytics
│   ├── bg.webp                      # Dashboard background
│   ├── css/                         # base, index, approval, report-chart, ui-refresh, board-alerts
│   ├── js/                          # common, index, approval, analytics, report-chart
│   └── vendor/leaflet/              # Vendored Leaflet library and icons
├── data/
│   └── osrm_roads.json              # Cached OSRM road geometries
├── docs/
│   ├── data_sources.pdf             # Data sources and zero-PII declaration
│   └── data_sources.docx            # Editable version of the same
├── .env.example                     # Environment configuration template
├── .gitignore                       # Excludes secrets, virtual environments, caches, databases, logs
├── requirements.txt                 # Python dependencies
└── README.md
```

The SQLite database `data/emergency.db` is created and seeded on first start.

## Quick Start

**Requirements:** Python 3.11+, a [Google AI Studio](https://aistudio.google.com/) API key and an internet connection (for Gemini, map tiles and the public OSRM fallback).

Run these commands from the project root.

### Windows (PowerShell)

```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env      # then add your GEMINI_API_KEY to .env
uvicorn backend.main:app --host 0.0.0.0 --port 8000
```

### Linux / macOS

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env             # then add your GEMINI_API_KEY to .env
uvicorn backend.main:app --host 0.0.0.0 --port 8000
```

Open `http://<PC-IP>:8000/` on the PC. `http://127.0.0.1:8000/api/health` shows the address placed in QR codes. The phone must be on the same network, and the firewall must allow inbound connections to Python (private networks).

### Environment variables (`.env`)

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `GEMINI_API_KEY` | Yes | none | Gemini key for triage, incident generation and the Copilot |
| `GEMINI_MODEL` | No | `gemini-3.5-flash-lite` | Model name (the team also tested with `gemini-3.1-flash-lite`) |
| `OSRM_URL` | No | `http://localhost:5000` | Preferred routing server |
| `APPROVAL_BASE_URL` | No | Auto-detected LAN IP | Base address inside the approval QR code |
| `APP_PORT` | No | `8000` | Port used in the auto-detected address; keep it equal to `--port` |
| `ADMIN_KEY` | No | none | If set, `POST /api/reset` requires the `X-Admin-Key` header |

Never commit `.env`.

### Optional: local OSRM with Docker

A local server avoids the rate limits of the public one and is recommended for live judging. These Linux/macOS commands use the [Geofabrik Kenya extract](https://download.geofabrik.de/africa/kenya.html); in PowerShell, use `curl.exe` and run each `docker` command on one line.

```bash
mkdir osrm && cd osrm
curl -L -O https://download.geofabrik.de/africa/kenya-latest.osm.pbf

docker run --rm -t -v "${PWD}:/data" ghcr.io/project-osrm/osrm-backend \
  osrm-extract -p /opt/car.lua /data/kenya-latest.osm.pbf
docker run --rm -t -v "${PWD}:/data" ghcr.io/project-osrm/osrm-backend \
  osrm-partition /data/kenya-latest.osrm
docker run --rm -t -v "${PWD}:/data" ghcr.io/project-osrm/osrm-backend \
  osrm-customize /data/kenya-latest.osrm
docker run -t -i -p 5000:5000 -v "${PWD}:/data" ghcr.io/project-osrm/osrm-backend \
  osrm-routed --algorithm mld --max-table-size 1000 /data/kenya-latest.osrm
```

## Judge Demo Flow

Start with `Reset`, and keep `⏱ Speed: 1x` while demonstrating scarcity so units stay busy longer.

| # | Action | What to look for |
|---|---|---|
| 1 | Set `Generate Incidents` to **30** and press `Dispatch Agent (30)` | ESI triage, assignments, written deferral reasons and a QR code |
| 2 | Scan the QR code, review and press `Approve and Dispatch Units` | The dashboard updates and draws road routes |
| 3 | In `Urgent Surge Trigger`, enter `Man collapsed, not breathing` and press `Submit Urgent Incident` | Preemption if no unit is free and an ESI 4-5 case is being served |
| 4 | Review the new plan and press `Reject Plan` | An alternative plan; the ESI 1 case stays protected |
| 5 | Approve the alternative | The diverted incident returns to the deferred queue |
| 6 | Press `⏱ Speed` to switch to 6x | Handovers, returning units and `AUTO-` dispatches |
| 7 | Ask the `Operations Copilot` about deferrals or ICU selection | An answer based on the current state |
| 8 | Press `After-Action Report`, then `📈 Open Analytics Page` | Metrics, ICU beds, audit log and charts |
| 9 | Press `Reset` | Units and ICU beds return to their starting state |

Generated reports differ between runs. If all 12 ICU beds are already reserved, a new critical case is deferred for that reason instead of being dispatched. `+10 Random Incidents` adds further load.

## Automated Verification Tests

The three suites use a temporary database, a fake Gemini and straight-line travel estimates, so they need **no API key, internet connection or running server**.

```bash
python backend/test_incident_lifecycle.py
python backend/test_reject_replan.py
python backend/test_returning_lifecycle.py
```

| Suite | Covers | Checks passed |
|---|---|---|
| `test_incident_lifecycle.py` | Incident states, handover, deferred queue, migration | 30 / 30 |
| `test_reject_replan.py` | Replanning, critical-case protection, human override | 79 / 79 |
| `test_returning_lifecycle.py` | Returning units, re-dispatch, auto-queue, reset | 107 / 107 |

These tests verify application logic. They do not measure Gemini triage accuracy or live routing.

## Data Governance and Ethical Limitations

See [`docs/data_sources.pdf`](docs/data_sources.pdf) (written in Arabic) for sources and assumptions.

### Data and privacy

- **Zero-PII declaration:** the project database and source code contain no real patient or citizen data.
- **Public data:** hospital names, levels and approximate locations; OpenStreetMap roads and tiles.
- **Simulated data:** ambulance positions, ICU bed counts (5 + 4 + 3 = 12) and incident reports. The absence of ICUs at the three Level 4 sites is also a simulation assumption.
- **Third parties:** report text and Copilot context are sent to the Gemini API, and coordinates are sent to the public OSRM server when the fallback is used. Do not enter real personal information.

### Limitations

- **Not clinically validated.** ESI was designed for emergency departments; applying it to text reports is an adaptation, and the model can misclassify.
- **Approval is not universal.** `AUTO-` dispatches from the deferred queue proceed without a new approval.
- **No user authentication.** Anyone on the network who has an approval link can approve or reject the plan. Run it on a trusted network only.
- **No live traffic.** ETAs are road-network estimates, and unit movement is simulated.
- **Simplified capacity.** ICU beds stay occupied after handover until `Reset`.
- **Routing limits.** The public OSRM server is rate-limited, so drawing many routes can be slow.

Map data © OpenStreetMap contributors (ODbL). Routing by OSRM. Maps drawn with Leaflet (BSD-2-Clause).
