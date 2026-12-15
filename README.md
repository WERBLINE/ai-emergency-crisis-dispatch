# Vanguard Knights — AI Emergency & Crisis Response Dispatch System

An intelligent emergency dispatch and crisis management platform in Nairobi that combines Emergency Severity Index (ESI) triage, real-world road routing via **OSRM**, and **Human-in-the-Loop** plan approval via link and **QR code**.

---

## 1. Project Structure

- **`backend/`**: FastAPI server, local database layer, OSRM routing client, and dispatch agent logic.
  - `main.py`: REST API endpoints, CORS configuration, and database initialization.
  - `osrm_client.py`: Computes real road travel times and `[lat, lon]` route geometries via OSRM.
  - `database.py`: Initializes and manages hospitals, ambulances, emergency calls, and `audit_logs`.
- **`frontend/`**: Interactive 2D web UI built with HTML/CSS/JavaScript and Leaflet maps.
  - `index.html`: Interactive map, dispatch controls, assistant chat panel, and post-crisis report view.
  - `approval.html`: Human-in-the-loop approval portal accessible via direct link or QR code.
  - `bg.png`: Background visual asset.

---

## 2. How to Run Locally

1. **Install dependencies (from the project root):**
   ```bash
   pip install fastapi uvicorn requests python-dotenv
