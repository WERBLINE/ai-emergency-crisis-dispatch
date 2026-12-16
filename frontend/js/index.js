/* index.html: the live dashboard. All data comes from the FastAPI server:
   units and hospitals from SQLite, plans from the LangGraph agent, road paths from OSRM.
   Nothing on this page is sample data. */

(function () {
  "use strict";
  const { api, esc, el, minutes, esiTag, statusBadge, localTime, url, params, replanNoteHtml, replanWasOpen } = VK;

  // The simulation sector: Upper Hill - Nairobi West - South B - Makadara (all 6 hospitals, 18 units; incident reports are written live by Gemini).
  const SECTOR_CENTER = [-1.2980, 36.8370];
  const SECTOR_BOUNDS = [[-1.3250, 36.7950], [-1.2720, 36.8850]];
  const DEFAULT_URGENT_POINT = { lat: -1.2950, lng: 36.8250 };   // central Nairobi, same as the server default
  const ROUTE_COLORS =["#f97316", "#22c55e", "#38bdf8", "#e879f9", "#fb7185", "#facc15", "#a78bfa", "#2dd4bf"];
  const routeColor = ambulanceId => ROUTE_COLORS[ambulanceId % ROUTE_COLORS.length];   // a unit keeps one colour everywhere

  const state = {
    ambulances: [],
    hospitals: [],
    incidents: [],       // ALL incidents ever reported (GET /api/state), not only the latest plan's
    activeRoutes: [],    // routes of every approved plan whose unit is still on that incident
    rejectedAt: null,    // when the dashboard saw the shown plan become REJECTED (it then waits for the alternative plan)
    waitingPlans: [],    // proposals still waiting for a human decision (drawn dashed)
    routesPending: false,// an approved plan is still waiting for its road paths
    plan: null,          // the plan shown in the sidebar card (GET /api/plans/{id}); the map shows everything
    busy: false,         // a long action (agent run, reset...) is in progress
    polling: false,
    timer: null,
    adminKey: null,      // only kept in memory, asked for when the server wants ADMIN_KEY
    urgentPoint: null,   // {lat, lng} clicked on the map, or null (then DEFAULT_URGENT_POINT is sent)
    boardFilter: "all",  // tab of the all-incidents board: all | dispatched | deferred | completed | prank
    boardFocusId: null,  // incident id whose row was last clicked (highlighted)
  };

  // ------------------------------------------------------------------ map

  // Locked to the sector: no zooming out to the country, and dragging stops at the edge.
  const map = L.map("map", {
    center: SECTOR_CENTER,
    zoom: 13,
    minZoom: 13,
    maxZoom: 18,
    maxBounds: SECTOR_BOUNDS,
    maxBoundsViscosity: 1.0,
  });
  L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    minZoom: 13,
    maxZoom: 18,
    attribution: '© <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a> contributors · routing by OSRM',
  }).addTo(map);

  // Prevent clicks/scrolls inside the top-right emergency HUD from triggering map clicks or zoom
  const emergencyHudEl = document.getElementById("mapEmergencyHud");
  if (emergencyHudEl && window.L && L.DomEvent) {
    L.DomEvent.disableClickPropagation(emergencyHudEl);
    L.DomEvent.disableScrollPropagation(emergencyHudEl);
  }

  // Tiles must fill the container once the CSS layout is final, and again whenever it is resized.
  window.addEventListener("load", () => map.invalidateSize());
  if (window.ResizeObserver) new ResizeObserver(() => map.invalidateSize()).observe(el("map"));

  const hospitalsLayer = L.layerGroup().addTo(map);
  const ambulancesLayer = L.layerGroup().addTo(map);
  const incidentsLayer = L.layerGroup().addTo(map);
  const incMarkers = new Map();            // incident id -> its map pin (only open incidents have one); the board opens its popup
  const routesLayer = L.layerGroup().addTo(map);
  const returnLayer = L.layerGroup().addTo(map);   // cyan drive-home lines of RETURNING units (kept apart: redrawn by their own pass)
  const testLayer = L.layerGroup().addTo(map);
  let urgentMarker = null;

  /** Marker whose centre sits exactly on the point; tooltips open just above it. */
  function divIcon(html, w, h = w) {
    return L.divIcon({ className: "vk-mk", html, iconSize: [w, h], iconAnchor: [w / 2, h / 2], tooltipAnchor: [0, -h / 2 - 2] });
  }

  // ------------------------------------------------------------------ marker badges (inline SVG, no emoji)
  // The map AND the legend build their icons from the functions below, so they can never drift apart.
  // Permanent labels stay ultra-short; names and details live in the hover tooltip and the click popup.

  const ESI_LABEL = { 1: "Resuscitation", 2: "Emergent", 3: "Urgent", 4: "Less Urgent", 5: "Non-Urgent" };

  // Shapes are filled white and cut out with var(--badge), the colour of the badge they sit on (see index.css).
  const SVG = {
    cross: '<svg class="ic" viewBox="0 0 16 16" width="12" height="12" aria-hidden="true"><path fill="#fff" d="M6 1.5h4V6h4.5v4H10v4.5H6V10H1.5V6H6z"/></svg>',
    h: '<svg class="ic" viewBox="0 0 16 16" width="13" height="13" aria-hidden="true"><path fill="#fff" d="M3 2h2.6v4.6h4.8V2H13v12h-2.6V9.2H5.6V14H3z"/></svg>',
    ambulance: '<svg class="ic" viewBox="0 0 24 14" width="17" height="10" aria-hidden="true">'
      + '<rect fill="#fff" x="0.8" y="1" width="14.4" height="9.4" rx="1.4"/>'
      + '<path fill="#fff" d="M16.2 3.2h3.6c.5 0 .9.2 1.2.6l2 2.8c.2.3.4.6.4 1v2.8h-7.2z"/>'
      + '<path class="cut" d="M17.6 4.6h2.1l1.7 2.3h-3.8z"/>'
      + '<path class="cut" d="M7.1 2.6h1.8v2.2h2.2v1.8H8.9v2.2H7.1V6.6H4.9V4.8h2.2z"/>'
      + '<circle class="wheel" cx="5.6" cy="11.4" r="2.1"/><circle class="wheel" cx="19" cy="11.4" r="2.1"/></svg>',
    pause: '<svg viewBox="0 0 10 10" width="8" height="8" aria-hidden="true"><rect fill="#fff" x="1.7" y="1.2" width="2.4" height="7.6" rx="0.6"/><rect fill="#fff" x="5.9" y="1.2" width="2.4" height="7.6" rx="0.6"/></svg>',
  };

  /** Each builder returns { html, w, h }: the badge markup and the size its marker box needs. */
  const badge = {
    hospital(icu, beds, level) {
      if (icu) {
        const label = `ICU ${beds}`;
        const w = Math.ceil(46 + 5.6 * String(beds).length);          // about 52 px for one digit
        return { w, h: 24, html: `<div class="hosp-badge icu" style="width:${w}px">${SVG.cross}<b>${esc(label)}</b></div>` };
      }
      return { w: 46, h: 24, html: `<div class="hosp-badge plain" style="width:46px">${SVG.h}<i>L${esc(level)}</i></div>` };
    },
    /** kind: "free" (AVAILABLE) | "busy" (BUSY) | "returning" (RETURNING). A boolean is still accepted: true = busy. */
    ambulance(unitCode, kind) {
      const k = kind === true ? "busy" : (kind === false || !kind ? "free" : kind);
      const s = k === "busy" ? 26 : 28;
      const number = String(unitCode).replace("AMB-", "");
      return { w: s, h: s, html: `<div class="amb-badge ${k}" style="width:${s}px;height:${s}px">${SVG.ambulance}<b>${esc(number)}</b></div>` };
    },
    incident(esi, deferred) {
      const level = Number(esi) >= 1 && Number(esi) <= 5 ? Number(esi) : 0;
      const pause = deferred ? `<span class="pause">${SVG.pause}</span>` : "";
      return { w: 24, h: 24, html: `<div class="inc-badge esi-${level}${deferred ? " deferred" : ""}">${esc(esi ?? "?")}${pause}</div>` };
    },
  };

  function badgeMarker(position, b, options) {
    return L.marker(position, { icon: divIcon(b.html, b.w, b.h), ...options });
  }

  function tooltip(marker, html) {
    return marker.bindTooltip(html, { direction: "top", className: "vk-tip", opacity: 1 });
  }

  /** Fills the legend with the very same badges the map uses. */
  function renderLegendIcons() {
    const icons = {
      "hosp-icu": () => badge.hospital(true, "N", 6),
      "hosp-plain": () => badge.hospital(false, 0, 4),
      "amb-free": () => badge.ambulance("AMB-01", "free"),
      "amb-busy": () => badge.ambulance("AMB-01", "busy"),
      "amb-returning": () => badge.ambulance("AMB-01", "returning"),
      "esi-1": () => badge.incident(1, false),
      "esi-2": () => badge.incident(2, false),
      "esi-3": () => badge.incident(3, false),
      "esi-4": () => badge.incident(4, false),
      "esi-5": () => badge.incident(5, false),
      "deferred": () => badge.incident("", true),
    };
    document.querySelectorAll("[data-icon]").forEach(node => {
      const make = icons[node.dataset.icon];
      if (make) node.innerHTML = make().html;
    });
  }

  // ------------------------------------------------------------------ anti-overlap
  // Markers whose true positions are within CLUSTER_DEG of an earlier marker are nudged ~15 m away from it
  // (fixed order: hospitals, units, incidents, each by id), so they never sit exactly on top of each other.
  // Only the drawn icon moves; routes and popups keep the real coordinates.
  const CLUSTER_DEG = 0.00015;
  const SPREAD_DEG = 0.00014;
  const SPREAD_ANGLES = [270, 90, 0, 180, 315, 45, 225, 135];   // degrees, in the order neighbours are placed
  let displayAt = new Map();

  // A prank / non-medical call is NOT a medical case: the server stores it with status FILTERED and no ESI level.
  // It gets no map pin, never appears among the deferred cases, and is shown only as a rejected entry in the side
  // panel / report, always with the white NONE badge (never an "ESI 5" badge).
  const isFilteredIncident = inc => Boolean(inc && (inc.status === "FILTERED" || inc.is_prank_or_non_medical));
  const noneTag = () => '<span class="none-tag" title="Non-medical call: no ESI level">NONE</span>';
  const filteredNote = summary => (summary.filtered ? ` and ${summary.filtered} rejected (hoax / non-medical)` : "");

  function computeDisplayPositions() {
    const placed = [];
    displayAt = new Map();
    const place = (key, lat, lon) => {
      const earlier = placed.filter(p => Math.abs(p.lat - lat) <= CLUSTER_DEG && Math.abs(p.lon - lon) <= CLUSTER_DEG).length;
      placed.push({ lat, lon });
      if (!earlier) { displayAt.set(key, [lat, lon]); return; }
      // South first, then north: hospital pills are wide but only 24 px tall, so a vertical nudge clears them.
      const k = earlier - 1;
      const angle = SPREAD_ANGLES[k % SPREAD_ANGLES.length] * Math.PI / 180;
      const radius = SPREAD_DEG * (1 + Math.floor(k / SPREAD_ANGLES.length) * 0.8);
      displayAt.set(key, [lat + radius * Math.sin(angle), lon + radius * Math.cos(angle)]);
    };
    [...state.hospitals].sort((a, b) => a.id - b.id).forEach(h => place(`h${h.id}`, h.lat, h.lon));
    // A RETURNING unit is drawn at its live point on the road, so it neither sits at its base nor pushes anyone away from it.
    [...state.ambulances].filter(a => !isReturning(a)).sort((a, b) => a.id - b.id).forEach(a => place(`a${a.id}`, a.lat, a.lon));
    [...state.incidents].filter(i => i.status !== "COMPLETED" && !isFilteredIncident(i)).sort((a, b) => a.id - b.id).forEach(i => place(`i${i.id}`, i.lat, i.lon));
  }

  const shownAt = (key, lat, lon) => displayAt.get(key) || [lat, lon];

  // ------------------------------------------------------------------ ambulance movement
  // The database keeps every unit at its base; the map moves the DRAWN marker along the approved street path.
  // One mission is a timeline of four consecutive segments, measured in SIMULATED seconds:
  //
  //   toIncident  base -> patient          lasts eta_to_incident_min       (fallback: road length at 40 km/h)
  //   pickup      parked at the patient    10 s
  //   toHospital  patient -> hospital bay  lasts eta_to_hospital_min       (fallback: road length at 40 km/h)
  //   handover    parked in the bay        12 s
  //
  // The moment the handover ends - the unit is still at the hospital - the page calls
  // POST /api/ambulances/{id}/complete and the server answers one of three things:
  //
  //   "reassigned"          a DEFERRED incident was waiting: the unit does NOT go home. A new mission starts at once,
  //                         from the hospital bay, along next_assignment.route_geometry (hospital -> patient -> hospital).
  //   "returning_to_base"   unit_status "RETURNING": nothing is waiting and the base is >= 30 m away. The SERVER owns the
  //                         drive home: GET /api/state then carries live_lat / live_lon, return_route, return_progress and
  //                         return_eta_remaining_min for that unit (see "RETURNING units" below). The unit stays dispatchable.
  //   "returning_to_base"   unit_status "AVAILABLE" (already_at_base): the base is < 30 m away, nothing to drive.
  //
  // Speed: a simulation clock turns real seconds into simulated seconds (1x or 6x). A unit's position is a pure
  // function of (clock - its start time), so changing the speed only re-anchors the clock: no marker ever jumps,
  // and redraws, refreshes and page reloads (the clock and start times live in localStorage) never restart a run.

  const FALLBACK_SPEED_MPS = 40 / 3.6;    // ~40 km/h, used only when a leg has no ETA
  const MIN_LEG_SECONDS = 5;              // a very short leg still visibly moves
  const PICKUP_SECONDS = 10;              // simulated: 10 s at 1x, ~1.7 s at 6x
  const HANDOVER_SECONDS = 12;            // simulated: 12 s at 1x, 2 s at 6x
  const BAY_METRES = 35;                  // the drop-off bay lies this far south-east of the hospital pin
  const BAY_CLEAR_PX = 29;                // on screen the bay must clear the ICU pill: 12 (pill) + 13 (unit) + gap
  const PICKUP_SHIFT = { x: 20, y: 17 };  // px: a unit at the patient stands beside the pin, never on top of it
  const PARK_PER_ROW = 4;                 // units sharing one hospital bay line up in a row
  const SPEEDS = [1, 6];
  const STARTS_KEY = "vk-sim-starts";     // route key -> { t: simulated start, from: [lat, lon] | null }
  const CLOCK_KEY = "vk-sim-clock";
  const RETURN_POLL_MS = 4000;            // while a unit is RETURNING the page re-reads /api/state this often (the server owns that drive)

  const PHASE_LABEL = {
    toIncident: "En Route to Patient",
    pickup: "Patient Loading",
    toHospital: "Transporting to Hospital",
    handover: "Hospital Handover",
    returning: "Returning to Base",
    waiting: "Awaiting New Route",
  };

  const anims = new Map();                // ambulance id -> mission record
  const ambMarkers = new Map();           // ambulance id -> { marker, sig, baseZ }
  const finished = new Set();             // route keys completed on this page, so a stale snapshot cannot replay them
  const returns = new Map();              // ambulance id -> drive-home record of a RETURNING unit (see "RETURNING units")
  const handoff = new Map();              // ambulance id -> [lat, lon] the marker was drawn at when /complete answered RETURNING
  const returnLines = new Map();          // ambulance id -> the cyan return_route polyline on the map
  let frameId = null;
  let lastLabelAt = 0;

  // ---- simulation clock

  const clock = { sim: 0, wall: Date.now(), speed: 1 };   // sim = simulated seconds at the real time `wall`
  try {
    const saved = JSON.parse(localStorage.getItem(CLOCK_KEY));
    if (saved && SPEEDS.includes(saved.speed) && Number.isFinite(saved.sim) && Number.isFinite(saved.wall) && saved.wall <= Date.now()) {
      Object.assign(clock, { sim: saved.sim, wall: saved.wall, speed: saved.speed });
    }
  } catch (_) { /* no storage: the clock simply starts now at 1x */ }
  try { localStorage.removeItem("vk-route-starts"); localStorage.removeItem("vk-sim-returns"); } catch (_) { /* old formats of previous versions */ }

  const simAt = wall => clock.sim + ((wall - clock.wall) / 1000) * clock.speed;
  const simNow = () => simAt(Date.now());
  function saveClock() { try { localStorage.setItem(CLOCK_KEY, JSON.stringify(clock)); } catch (_) { /* private mode: fine */ } }

  /** Switches the playback speed at this very instant: the clock is re-anchored, so every unit stays where it is. */
  function setSpeed(speed) {
    if (!SPEEDS.includes(speed) || speed === clock.speed) return;
    const wall = Date.now();
    const ratio = clock.speed / speed;                  // real time left on a drive home scales by old / new
    clock.sim = simAt(wall);
    clock.wall = wall;
    clock.speed = speed;
    saveClock();
    // The server paces every RETURNING unit with the same speed. Change the pace of the drawn drives right now (from where
    // each marker is), so nothing waits for the network; the server's answer then only fine-tunes it.
    returns.forEach((rec, id) => returns.set(id, rescaleReturnRecord(rec, wall, ratio)));
    renderSpeedButton();
    refreshOpenLabels();
    syncSimSpeed().then(() => refreshState()).catch(() => { /* the next poll repeats it (/api/state?speed=) */ });
  }

  /** Tells the server which speed the dashboard plays at (POST /api/sim/speed). Never throws: a poll carries ?speed= anyway. */
  async function syncSimSpeed() {
    try {
      await api("/api/sim/speed", { method: "POST", body: { speed: clock.speed }, timeoutMs: 10000 });
      return true;
    } catch (_) { return false; }
  }

  function renderSpeedButton() {
    const button = el("speedBtn");
    const fast = clock.speed !== 1;
    button.textContent = fast ? "⏩ Speed (For Simulation): 6x" : "⏱ Speed (Normal): 1x";
    button.classList.toggle("active", fast);
    button.setAttribute("aria-pressed", String(fast));
  }

  // ---- geometry

  /** Metres between two [lat, lon] points (flat-earth maths is exact enough at city scale). */
  const metres = (a, b) => {
    const k = Math.cos(((a[0] + b[0]) / 2) * Math.PI / 180);
    return Math.hypot((b[0] - a[0]) * 110574, (b[1] - a[1]) * 111320 * k);
  };
  const lengthOf = points => points.reduce((sum, p, i) => (i ? sum + metres(points[i - 1], p) : 0), 0);
  const withoutRepeats = points => points.filter((p, i) => i === 0 || metres(points[i - 1], p) > 0.3);

  /** A point `distance` metres south-east of `from`: the drop-off bay beside a hospital. */
  function southEastOf(from, distance) {
    const d = distance * Math.SQRT1_2;
    return [from[0] - d / 110574, from[1] + d / (111320 * Math.cos(from[0] * Math.PI / 180))];
  }

  function makePath(points) {
    const pts = withoutRepeats(points);
    const cum = [0];
    for (let i = 1; i < pts.length; i++) cum.push(cum[i - 1] + metres(pts[i - 1], pts[i]));
    return { pts, cum, total: cum[cum.length - 1] };
  }

  /** The point a fraction f (0..1) of the way along a path. */
  function pointAlong(path, f) {
    const { pts, cum, total } = path;
    if (pts.length === 1 || total === 0 || f >= 1) return pts[pts.length - 1];
    if (f <= 0) return pts[0];
    const d = f * total;
    let i = 1;
    while (i < cum.length - 1 && cum[i] < d) i++;
    const t = (d - cum[i - 1]) / (cum[i] - cum[i - 1] || 1);
    const a = pts[i - 1], b = pts[i];
    return [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t];
  }

  /** Index of the road vertex nearest to a point (the first one on a tie). */
  function nearestIndex(geometry, point) {
    let index = 0, nearest = Infinity;
    geometry.forEach((p, i) => { const d = metres(p, point); if (d < nearest) { nearest = d; index = i; } });
    return index;
  }

  /**
   * A preempted unit is somewhere on screen, but the new road path starts at its base. Join the new path at the
   * closest point of the leg towards the patient (never later, so the pick-up cannot be skipped).
   */
  function joinPoint(geometry, from, patient) {
    const split = nearestIndex(geometry, patient);       // the vertex closest to the patient ends the first leg
    let pick = { i: 0, point: geometry[0], d: Infinity };
    for (let i = 0; i < split; i++) {
      const a = geometry[i], b = geometry[i + 1];
      const kx = 111320 * Math.cos(a[0] * Math.PI / 180);
      const bx = (b[1] - a[1]) * kx, by = (b[0] - a[0]) * 110574;
      const px = (from[1] - a[1]) * kx, py = (from[0] - a[0]) * 110574;
      const len2 = bx * bx + by * by;
      const t = len2 ? Math.max(0, Math.min(1, (px * bx + py * by) / len2)) : 0;
      const point = [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t];
      const d = metres(from, point);
      if (d < pick.d) pick = { i, point, d };
    }
    return pick;
  }

  // ---- mission timeline

  /** Seconds for one leg: the plan's own ETA, or the road length at ~40 km/h when the plan has none. */
  function legSeconds(etaMinutes, roadMetres) {
    const known = typeof etaMinutes === "number" && Number.isFinite(etaMinutes) && etaMinutes >= 0;
    return Math.max(MIN_LEG_SECONDS, known ? etaMinutes * 60 : roadMetres / FALLBACK_SPEED_MPS);
  }

  const driveSegment = (phase, points, seconds) => ({ phase, kind: "drive", path: makePath(points), dur: seconds, t0: 0 });
  const waitSegment = (phase, point, seconds) => ({ phase, kind: "wait", path: makePath([point]), dur: seconds, t0: 0 });

  /**
   * The whole mission of one unit. `origin` is where the run starts: the unit's base, or - for a unit sent straight on
   * from a hospital by the deferred queue - the bay it is parked in. `from` is set for a preempted unit: it leaves from
   * where it is drawn instead of from its origin, and the first leg lasts only as long as the rest of that road takes.
   */
  function makeMission({ key, route, geometry, origin, hospital, patient, from, simStart }) {
    const patientAt = [patient.lat, patient.lon];
    const hospitalAt = [hospital.lat, hospital.lon];
    const split = nearestIndex(geometry, patientAt);
    const bay = southEastOf(hospitalAt, BAY_METRES);

    const fullLeg1 = [origin, ...geometry.slice(0, split + 1)];      // origin -> patient
    const leg2 = [...geometry.slice(split), bay];                    // patient -> drop-off bay beside the hospital
    const secs1 = legSeconds(route.eta_to_incident_min, lengthOf(fullLeg1));
    const secs2 = legSeconds(route.eta_to_hospital_min, lengthOf(leg2));

    let leg1 = fullLeg1, leg1Seconds = secs1;
    if (from) {
      const join = joinPoint(geometry, from, patientAt);
      leg1 = [from, join.point, ...geometry.slice(join.i + 1, split + 1)];
      leg1Seconds = Math.max(2, secs1 * lengthOf(leg1) / Math.max(lengthOf(fullLeg1), 1));
    }

    const segs = [
      driveSegment("toIncident", leg1, leg1Seconds),
      waitSegment("pickup", leg1[leg1.length - 1], PICKUP_SECONDS),
      driveSegment("toHospital", leg2, secs2),
      waitSegment("handover", bay, HANDOVER_SECONDS),
    ];
    let total = 0;
    segs.forEach(s => { s.t0 = total; total += s.dur; });
    return {
      key, ambulanceId: route.ambulance_id, incidentId: route.incident_id, hospitalId: route.hospital_id, hospitalAt,
      segs, total, simStart, from: from || null,
      state: "running",              // running -> completing (reported to the server) -> removed
      phase: null,
      kind: "mission",
      bay,                           // where the unit stands when the handover ends
    };
  }

  /** A unit that has no road path right now: held exactly where it is on the map. */
  const frozenMission = (point, simT) => ({
    key: null, ambulanceId: null, incidentId: null, hospitalId: null, hospitalAt: null,
    segs: [{ phase: "waiting", kind: "wait", path: makePath([point]), dur: Infinity, t0: 0 }],
    total: Infinity, simStart: simT, from: null, state: "frozen", phase: "waiting",
  });

  /** Where a mission is at simulated time simT, which phase it is in and how long each part still takes. */
  function evaluate(anim, simT) {
    const elapsed = Math.max(0, simT - anim.simStart);
    if (elapsed >= anim.total) {
      const last = anim.segs[anim.segs.length - 1];
      return { pos: last.path.pts[last.path.pts.length - 1], phase: last.phase, kind: last.kind, finished: true, phaseLeft: 0, missionLeft: 0 };
    }
    const seg = anim.segs.find(s => elapsed < s.t0 + s.dur) || anim.segs[anim.segs.length - 1];
    const pos = seg.kind === "wait" ? seg.path.pts[0] : pointAlong(seg.path, seg.dur > 0 ? (elapsed - seg.t0) / seg.dur : 1);
    return { pos, phase: seg.phase, kind: seg.kind, finished: false, phaseLeft: seg.t0 + seg.dur - elapsed, missionLeft: anim.total - elapsed };
  }

  // Only a per-viewer convenience: when each run started (and where a preempted unit joined), so a page reload
  // carries on instead of restarting it.
  function loadStarts() { try { return JSON.parse(localStorage.getItem(STARTS_KEY)) || {}; } catch (_) { return {}; } }
  function saveStarts(starts) { try { localStorage.setItem(STARTS_KEY, JSON.stringify(starts)); } catch (_) { /* private mode: fine */ } }
  const validPoint = p => Array.isArray(p) && p.length === 2 && p.every(Number.isFinite);

  // ---- RETURNING units (the drive home is owned by the SERVER)
  // GET /api/state gives a RETURNING unit: lat / lon = its permanent base, live_lat / live_lon = where it is right now,
  // return_route (hospital -> base), return_progress (0..1) and return_eta_remaining_min. The page only interpolates
  // between two reads: from the live point, along what is left of return_route, over the remaining ETA, in REAL time
  // (the server's clock does not know the 1x / 6x simulation speed). Every read re-anchors the record; the small
  // difference between "where the marker is drawn" and "where the server says it is" is blended out, so nothing jumps.
  //
  // RETURN START (the Node self-test extracts everything down to RETURN END)
  const RETURN_COLOR = "#06b6d4";                         // = --mk-return in index.css
  const UNIT_COLOR = { free: "#f97316", busy: "#475569", returning: RETURN_COLOR };   // = --mk-free / --mk-busy / --mk-return
  const RETURN_BLEND_MS = 3000;                           // a correction towards the server's position fades out over this long
  const RETURN_ROUTE_STYLE = { color: RETURN_COLOR, weight: 4, opacity: 0.9, dashArray: "2 7", lineCap: "round" };

  const isReturning = a => Boolean(a && a.status === "RETURNING");
  const unitKind = a => (a && a.status === "BUSY" ? "busy" : isReturning(a) ? "returning" : "free");
  const unitColor = a => UNIT_COLOR[unitKind(a)];

  /** {lat, lon} or [lat, lon] -> [lat, lon]; anything else (null, NaN, a missing key) -> null. */
  function asPoint(value) {
    if (Array.isArray(value)) return validPoint(value) ? [value[0], value[1]] : null;
    if (value && typeof value === "object") {
      const p = [value.lat, value.lon];
      return validPoint(p) ? p : null;
    }
    return null;
  }

  /** Where a unit really is: its live point while RETURNING (its base only if the live point is missing), else its base. */
  function livePoint(a) {
    const live = isReturning(a) ? asPoint([a.live_lat, a.live_lon]) : null;
    return live || [a.lat, a.lon];
  }

  /** Closest point to `p` on the segment a-b (flat-earth metres, like the rest of the page). */
  function projectOnSegment(a, b, p) {
    const kx = 111320 * Math.cos(a[0] * Math.PI / 180);
    const bx = (b[1] - a[1]) * kx, by = (b[0] - a[0]) * 110574;
    const px = (p[1] - a[1]) * kx, py = (p[0] - a[0]) * 110574;
    const len2 = bx * bx + by * by;
    const t = len2 ? Math.max(0, Math.min(1, (px * bx + py * by) / len2)) : 0;
    return [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t];
  }

  /** What is left of the drive home: `from` -> (its projection on return_route) -> the rest of the route -> the base. */
  function remainingReturnPath(route, from, base) {
    const pts = Array.isArray(route) ? route.map(asPoint).filter(Boolean) : [];
    const path = [from];
    if (pts.length >= 2) {
      let best = { i: 0, point: pts[0], d: Infinity };
      for (let i = 0; i < pts.length - 1; i++) {
        const point = projectOnSegment(pts[i], pts[i + 1], from);
        const d = metres(from, point);
        if (d < best.d) best = { i, point, d };
      }
      path.push(best.point, ...pts.slice(best.i + 1));
    }
    if (metres(path[path.length - 1], base) > 1) path.push(base);     // always ends exactly on the base
    return withoutRepeats(path);
  }

  /**
   * The drive-home record of one RETURNING unit, anchored at wall-clock time `wall`.
   * `drawnAt` is where the marker is drawn right now (null the first time): the gap to the server's point fades out.
   */
  function makeReturnRecord(a, wall, drawnAt) {
    const base = [a.lat, a.lon];
    const from = livePoint(a);
    const path = makePath(remainingReturnPath(a.return_route, from, base));
    const eta = Number(a.return_eta_remaining_min);
    const etaMs = a.return_eta_remaining_min !== null && a.return_eta_remaining_min !== undefined && Number.isFinite(eta) && eta >= 0
      ? eta * 60000
      : (path.total / FALLBACK_SPEED_MPS) * 1000;                    // no ETA from the server: road length at ~40 km/h
    const p0 = Number(a.return_progress);
    return {
      id: a.id, unitCode: a.unit_code, base, path, t0: wall, etaMs,
      p0: a.return_progress !== null && a.return_progress !== undefined && Number.isFinite(p0) ? Math.min(1, Math.max(0, p0)) : 0,
      route: Array.isArray(a.return_route) ? a.return_route.map(asPoint).filter(Boolean) : [],
      offset: validPoint(drawnAt) ? [drawnAt[0] - from[0], drawnAt[1] - from[1]] : [0, 0],
      arrivalAsked: 0,
    };
  }
  const returnFraction = (rec, wall) => (rec.etaMs <= 0 ? 1 : Math.min(1, Math.max(0, (wall - rec.t0) / rec.etaMs)));
  /** Overall progress of the whole drive home (0..1), for the popup. */
  const returnProgressAt = (rec, wall) => rec.p0 + (1 - rec.p0) * returnFraction(rec, wall);
  const returnEtaLeftSec = (rec, wall) => Math.max(0, (rec.etaMs - (wall - rec.t0)) / 1000);     // REAL seconds (the server already divides by the speed)

  /**
   * The simulation speed changed: carry the drive on from where the marker is drawn now, over the remaining REAL time
   * scaled by `ratio` (old speed / new speed). Progress and position are continuous, only the pace changes.
   */
  function rescaleReturnRecord(rec, wall, ratio) {
    const pos = returnPosAt(rec, wall);
    const remaining = Math.max(0, rec.etaMs - (wall - rec.t0));
    return {
      ...rec, t0: wall, etaMs: remaining * ratio, p0: returnProgressAt(rec, wall), offset: [0, 0],
      path: makePath(remainingReturnPath(rec.route, pos, rec.base)),
    };
  }
  function returnPosAt(rec, wall) {
    const pos = pointAlong(rec.path, returnFraction(rec, wall));
    const k = Math.max(0, 1 - (wall - rec.t0) / RETURN_BLEND_MS);
    return k > 0 ? [pos[0] + rec.offset[0] * k, pos[1] + rec.offset[1] * k] : pos;
  }

  /** Where a run that starts mid-drive-home begins: the point the server recorded, else where the marker is drawn. Never the base. */
  function midRouteOrigin(route, drawnAt) {
    if (!route || !route.from_returning) return null;
    return asPoint(route.route_origin) || (validPoint(drawnAt) ? drawnAt : null);
  }

  /** What the /complete answer means for the unit: "reassigned" | "returning" | "available" | "none". */
  function completeOutcome(result) {
    if (!result) return { kind: "none", unitStatus: null };
    const unitStatus = result.unit_status || null;
    if (result.status === "reassigned" && result.next_assignment) return { kind: "reassigned", unitStatus: unitStatus || "BUSY" };
    if (unitStatus === "RETURNING") return { kind: "returning", unitStatus };
    if (unitStatus === "AVAILABLE" || result.already_at_base || result.already_available) return { kind: "available", unitStatus: "AVAILABLE" };
    if (result.status === "returning_to_base") return { kind: "returning", unitStatus: "RETURNING" };
    return { kind: "none", unitStatus };
  }
  // RETURN END

  /** Where a unit that is sent on from a hospital starts: the bay it is parked in (the road path itself begins at the pin). */
  function reassignedOrigin(route, geometry, hospById) {
    const from = hospById.get(route.from_hospital_id);
    return from ? southEastOf([from.lat, from.lon], BAY_METRES) : geometry[0];
  }

  /** Looks at the latest server state and starts, keeps, holds or drops each unit's mission. */
  function syncAnimations() {
    const simT = simNow();
    const wall = Date.now();
    const starts = loadStarts();
    const kept = {};
    const unitById = new Map(state.ambulances.map(a => [a.id, a]));
    const hospById = new Map(state.hospitals.map(h => [h.id, h]));
    const incById = new Map(state.incidents.map(i => [i.id, i]));
    const routed = new Set();

    state.activeRoutes.forEach(r => {
      const geometry = r.route_geometry;
      if (!geometry || geometry.length < 2) return;     // road path not attached yet (or routing failed): the unit stays put
      const unit = unitById.get(r.ambulance_id), hospital = hospById.get(r.hospital_id), patient = incById.get(r.incident_id);
      if (!unit || !hospital || !patient) return;
      routed.add(r.ambulance_id);

      const key = `${r.plan_id}:${r.ambulance_id}:${r.incident_id}`;
      if (finished.has(key)) return;                    // already handed back to the server from this page
      const existing = anims.get(r.ambulance_id);
      if (existing && existing.key === key) { kept[key] = { t: existing.simStart, from: existing.from }; return; }

      // A unit re-dispatched while RETURNING starts where it IS on the road home (route_origin), never at its base.
      const drive = returns.get(r.ambulance_id);        // its drive-home record from the previous read, if this page saw it
      const drawnNow = drive ? returnPosAt(drive, wall) : null;
      const midRoute = midRouteOrigin(r, drawnNow);
      const origin = r.reassigned ? reassignedOrigin(r, geometry, hospById) : (midRoute || shownAt(`a${unit.id}`, unit.lat, unit.lon));
      let from = null, simStart;
      if (existing) {                                   // preempted: cancel the current leg, carry on from where the marker is now
        from = evaluate(existing, simT).pos;
        simStart = simT;
      } else if (drawnNow) {                            // RETURNING -> BUSY: carry on from the drawn marker, the road path joins it
        from = drawnNow;
        simStart = simT;
        returns.delete(r.ambulance_id);
      } else {                                          // first sight of this run (or a reload): resume from the saved start
        const saved = starts[key];
        simStart = saved && Number.isFinite(saved.t) ? Math.min(saved.t, simT) : simT;
        from = saved && validPoint(saved.from) ? saved.from : null;
      }
      anims.set(r.ambulance_id, makeMission({ key, route: r, geometry, origin, hospital, patient, from, simStart }));
      kept[key] = { t: simStart, from };
    });

    // A unit re-dispatched mid-drive whose road path has not arrived yet (route_ready false): hold the marker exactly where it
    // is on the road home. It must never fall back to the base while it waits for its new path.
    state.activeRoutes.forEach(r => {
      if (routed.has(r.ambulance_id) || !r.from_returning || finished.has(`${r.plan_id}:${r.ambulance_id}:${r.incident_id}`)) return;
      if (anims.has(r.ambulance_id)) return;            // already held, or running its previous mission
      const drive = returns.get(r.ambulance_id);
      const point = drive ? returnPosAt(drive, wall) : asPoint(r.route_origin);
      if (point) anims.set(r.ambulance_id, frozenMission(point, simT));
    });

    anims.forEach((anim, id) => {
      const unit = unitById.get(id);
      // A mission of a unit that is AVAILABLE (or RETURNING: the server owns that drive) is over.
      if (!unit || unit.status === "AVAILABLE" || unit.status === "RETURNING") { anims.delete(id); return; }
      if (!routed.has(id) && anim.state === "running") {
        // Its old route is gone (preempted) and the new road path is not here yet: stay put, never snap back.
        anims.set(id, frozenMission(evaluate(anim, simT).pos, simT));
      }
    });
    saveStarts(kept);

    syncReturns(wall);

    // A BUSY unit that serves no incident and that this page never saw start a run is a leftover of an older server:
    // put it back at its base right away.
    state.ambulances.forEach(unit => {
      if (unit.status === "BUSY" && unit.current_incident_id == null && !anims.has(unit.id)) reportArrival(unit.id);
    });
  }

  /**
   * One drive-home record per RETURNING unit, re-anchored at every read of /api/state. A unit that is no longer
   * RETURNING (AVAILABLE at its base, or BUSY on a new incident) loses its record and its cyan line at once.
   * A record that is still wanted keeps the marker where it is drawn: the gap to the server's point fades out.
   */
  function syncReturns(wall) {
    const live = new Set();
    state.ambulances.forEach(a => {
      if (!isReturning(a)) return;
      live.add(a.id);
      const prev = returns.get(a.id);
      const drawnAt = prev ? returnPosAt(prev, wall) : (handoff.get(a.id) || null);   // handoff: the bay it just left (see finishMission)
      handoff.delete(a.id);
      const rec = makeReturnRecord(a, wall, drawnAt);
      if (prev) rec.arrivalAsked = prev.arrivalAsked;
      returns.set(a.id, rec);
    });
    returns.forEach((rec, id) => { if (!live.has(id)) returns.delete(id); });
    handoff.clear();                                    // a hand-off point is only good for the read that follows /complete
  }

  /** Glow while driving; a unit at the patient or in the hospital bay stands beside the pin, never on top of it. */
  function applyMarkerLooks() {
    const simT = simNow();
    const zoom = map.getZoom();
    const view = new Map();
    anims.forEach((anim, id) => view.set(id, evaluate(anim, simT)));

    const inBay = new Map();                            // hospital id -> units handing over a patient there
    [...view.entries()].sort((x, y) => x[0] - y[0]).forEach(([id, s]) => {
      if (s.phase !== "handover") return;
      const hospitalId = anims.get(id).hospitalId;
      if (!inBay.has(hospitalId)) inBay.set(hospitalId, []);
      inBay.get(hospitalId).push(id);
    });

    ambMarkers.forEach((entry, id) => {
      const root = entry.marker.getElement();
      const node = root && root.querySelector(".amb-badge");
      if (!node) return;
      const s = view.get(id);
      const drive = returns.get(id);                                   // a RETURNING unit glows in the return colour while it drives
      const unit = unitNow(id);
      const returningNow = Boolean(drive && unit && isReturning(unit) && returnFraction(drive, Date.now()) < 1);
      const driving = returningNow || Boolean(s && s.kind === "drive" && !s.finished);
      node.classList.toggle("moving", driving);
      if (driving) node.style.setProperty("--glow", returningNow ? RETURN_COLOR : routeColor(id));
      entry.marker.setZIndexOffset(driving ? 600 : entry.baseZ);       // above incidents, still below ICU badges

      let shift = "";
      if (s && s.phase === "pickup") {
        shift = `translate(${PICKUP_SHIFT.x}px, ${PICKUP_SHIFT.y}px)`;
      } else if (s && s.phase === "handover") {
        // The bay is 35 m south-east of the pin. Zoomed out that is only a pixel or two, so top it up on screen.
        const anim = anims.get(id);
        const metresPerPx = 156543.03392 * Math.cos(anim.hospitalAt[0] * Math.PI / 180) / 2 ** zoom;
        const extra = Math.max(0, BAY_CLEAR_PX - (BAY_METRES * Math.SQRT1_2) / metresPerPx);
        const group = inBay.get(anim.hospitalId);
        const slot = group.indexOf(id);
        const row = Math.floor(slot / PARK_PER_ROW), col = slot % PARK_PER_ROW;
        const inRow = Math.min(PARK_PER_ROW, group.length - row * PARK_PER_ROW);
        shift = `translate(${(extra * 0.6 + (col - (inRow - 1) / 2) * 31).toFixed(1)}px, ${(extra + row * 30).toFixed(1)}px)`;
      }
      node.style.transform = shift;
    });
  }

  // ---- live labels (tooltip and popup)

  /** 125 -> "02:05". Simulated seconds, so at 6x the clock runs six times faster than a wall clock. */
  function mmss(seconds) {
    if (!Number.isFinite(seconds)) return "—";
    const s = Math.max(0, Math.ceil(seconds));
    return `${String(Math.floor(s / 60)).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`;
  }
  const clockHtml = seconds => `<span class="eta-clock">${mmss(seconds)}</span>`;
  const unitNow = id => state.ambulances.find(a => a.id === id);

  /** Phase name; while the unit is parked (pickup / handover) it carries its own ticking countdown, e.g. "Hospital Handover (00:12)". */
  const phaseText = s => s.kind === "wait" && Number.isFinite(s.phaseLeft) && s.phase !== "waiting"
    ? `${PHASE_LABEL[s.phase]} (<bdi>${clockHtml(s.phaseLeft)}</bdi>)`
    : PHASE_LABEL[s.phase];

  function ambulanceTip(id) {
    const a = unitNow(id);
    if (!a) return "";
    if (isReturning(a)) {
      const rec = returns.get(id);
      return `<bdi>${esc(a.unit_code)}</bdi> · Returning to Base${rec ? ` · Remaining <bdi>${clockHtml(returnEtaLeftSec(rec, Date.now()) * clock.speed)}</bdi>` : ""}`;
    }
    const anim = anims.get(id);
    if (!anim) return `<bdi>${esc(a.unit_code)}</bdi> · ${a.status === "BUSY" ? "Busy" : "Available"}`;
    const s = evaluate(anim, simNow());
    const parkedAtHospital = s.phase === "handover";     // the mission countdown would only repeat the handover one
    return `<bdi>${esc(a.unit_code)}</bdi> · ${phaseText(s)}${Number.isFinite(s.missionLeft) && !parkedAtHospital ? ` · Remaining ${clockHtml(s.missionLeft)}` : ""}`;
  }

  /** Popup of a RETURNING unit: the "Returning to Base" badge and the remaining return ETA (ticks between two reads of /api/state). */
  function returningPopup(a) {
    const rec = returns.get(a.id);
    const head = `<strong>${esc(a.unit_code)}</strong><br>
      Status: <span class="ret-badge">Returning to Base</span> (<bdi>RETURNING</bdi>)<br>
      <span class="muted">Still available for dispatch while returning</span>`;
    if (!rec) return `<div class="popup amb-popup">${head}</div>`;
    const wall = Date.now();
    const left = returnEtaLeftSec(rec, wall) * clock.speed;      // simulated seconds, like every other countdown (6x runs 6x faster)
    return `<div class="popup amb-popup">${head}<dl class="rows">
      <dt>ETA to Base</dt><dd>${clockHtml(left)} <small>(≈ <bdi>${minutes(left / 60)}</bdi> min)</small></dd>
      <dt>Sim Speed</dt><dd><bdi>${clock.speed}x</bdi></dd>
      <dt>Return Progress</dt><dd><bdi>${Math.round(returnProgressAt(rec, wall) * 100)}%</bdi></dd></dl></div>`;
  }

  function ambulancePopup(id) {
    const a = unitNow(id);
    if (!a) return "";
    if (isReturning(a)) return returningPopup(a);
    const busy = a.status === "BUSY";
    const head = `<strong>${esc(a.unit_code)}</strong><br>
      Status: ${busy ? "Busy (BUSY)" : "Available (AVAILABLE)"}
      ${busy && a.current_esi_level ? `<br>Serving incident, ESI ${esc(a.current_esi_level)}` : ""}`;
    const anim = anims.get(id);
    if (!anim) return `<div class="popup amb-popup">${head}</div>`;
    const s = evaluate(anim, simNow());
    const timed = Number.isFinite(s.missionLeft);
    return `<div class="popup amb-popup">${head}<dl class="rows">
      <dt>Phase</dt><dd><span class="phase p-${s.phase}">${phaseText(s)}</span></dd>
      ${timed ? `<dt>Phase Remaining</dt><dd>${clockHtml(s.phaseLeft)}</dd>
      <dt>Mission Remaining</dt><dd>${clockHtml(s.missionLeft)}</dd>` : ""}
      <dt>Sim Speed</dt><dd><bdi>${clock.speed}x</bdi></dd></dl></div>`;
  }

  /** Re-renders the tooltip and popup that are open right now (content functions are re-evaluated by update()). */
  function refreshOpenLabels() {
    ambMarkers.forEach(entry => {
      const marker = entry.marker;
      if (marker.isTooltipOpen()) marker.getTooltip().update();
      if (marker.isPopupOpen()) marker.getPopup().update();
    });
  }

  // ---- the animation loop

  function frame() {
    frameId = null;
    const wall = Date.now();
    const simT = simAt(wall);
    let running = false, looksChanged = false;
    anims.forEach((anim, id) => {
      if (anim.state !== "running") return;
      const s = evaluate(anim, simT);
      const entry = ambMarkers.get(id);
      if (entry && s.pos !== anim.lastPos) { entry.marker.setLatLng(s.pos); anim.lastPos = s.pos; }
      if (s.phase !== anim.phase) { anim.phase = s.phase; looksChanged = true; }
      if (s.finished) {
        anim.state = "completing";                      // tell the server (once) and keep the marker where it stands
        looksChanged = true;
        finishMission(id, anim);                        // handover done, the unit is still at the hospital
      } else running = true;
    });
    // RETURNING units: glide along what is left of return_route; at the end ask the server to confirm the arrival.
    returns.forEach((rec, id) => {
      const entry = ambMarkers.get(id);
      const unit = unitNow(id);
      if (!unit || !isReturning(unit)) return;
      const pos = returnPosAt(rec, wall);
      if (entry) entry.marker.setLatLng(pos);
      if (returnFraction(rec, wall) >= 1) {
        removeReturnLine(id);                           // arrived: the cyan line goes now, the server confirms right after
        if (wall - rec.arrivalAsked >= RETURN_POLL_MS) { rec.arrivalAsked = wall; reportReturnArrival(id, rec); }
      }
      running = true;                                   // keep the loop alive while any unit still drives home (or waits for the server)
    });
    if (looksChanged) applyMarkerLooks();
    if (wall - lastLabelAt >= 250) { lastLabelAt = wall; refreshOpenLabels(); tickBoardEtas(); }   // the countdowns tick
    if (running) frameId = requestAnimationFrame(frame);
  }

  function ensureLoop() {
    if (frameId === null && ([...anims.values()].some(a => a.state === "running") || returns.size)) frameId = requestAnimationFrame(frame);
  }

  /**
   * The handover is done and the unit is still at the hospital: POST /api/ambulances/{id}/complete.
   * The server answers with the unit's new state (see completeOutcome):
   *   "reassigned"                       a deferred incident was waiting: drive straight on from here (unit stays BUSY)
   *   unit_status "RETURNING"            nothing waits, the base is far: the unit is dispatchable and the SERVER drives it
   *                                      home; the next /api/state carries its live position and return_route
   *   unit_status "AVAILABLE"            the base is within 30 m: nothing to drive
   */
  async function finishMission(id, anim) {
    let result = null;
    try {
      result = await api(`/api/ambulances/${id}/complete`, {
        method: "POST",
        body: { incident_id: anim.incidentId },
        timeoutMs: 40000,                               // the server may be fetching a road route from OSRM
      });
    } catch (error) {
      if (error.status !== 409 && error.status !== 404) {
        // Server or network trouble: the unit waits at the hospital and the report is repeated shortly.
        setTimeout(() => { if (anims.get(id) === anim) finishMission(id, anim); }, 4000);
        return;
      }
      // 409 / 404: the unit already serves another incident (or the data was reset). Nothing to complete; just resync.
    }
    finished.add(anim.key);

    const unit = unitNow(id);
    const code = result && result.unit_code ? result.unit_code : (unit ? unit.unit_code : `#${id}`);
    const outcome = completeOutcome(result);
    let message = null;
    if (outcome.kind === "reassigned") {
      startReassigned(id, anim, result.next_assignment);
      message = `${code} completed handover and proceeded directly from the hospital to deferred incident #${result.next_assignment.incident_id}.`;
    } else {
      // The mission is over either way. A RETURNING unit is drawn from the server's live position from now on, starting
      // at the bay it stands in (so the marker glides from there instead of jumping to the hospital pin).
      const drawnAt = evaluate(anim, simNow()).pos;
      if (anims.get(id) === anim) anims.delete(id);
      if (outcome.kind === "returning") {
        handoff.set(id, drawnAt);
        message = `${code} completed handover and is returning to base (RETURNING); still available for dispatch.`;
      } else if (outcome.kind === "available") {
        message = `${code} completed handover and is at base, available.`;
      }
    }
    try { await refreshState(); } catch (_) { /* the next refresh repairs the picture */ }
    if (message && !state.busy) setStatus(message, "ok");
  }

  /** "reassigned": the unit leaves the hospital bay it stands in along the new route, never touching its base. */
  function startReassigned(id, oldAnim, assignment) {
    const key = `${assignment.plan_id}:${id}:${assignment.incident_id}`;
    const current = anims.get(id);
    if (current && current.key === key) return;         // a refresh that ran meanwhile already started it
    const hospital = state.hospitals.find(h => h.id === assignment.hospital_id);
    const patient = assignment.incident;
    const geometry = assignment.route_geometry;
    if (!hospital || !patient || !geometry || geometry.length < 2) {   // cannot draw it now: refreshState() rebuilds it from /api/state
      if (anims.get(id) === oldAnim) anims.delete(id);
      return;
    }
    const simT = simNow();
    const origin = evaluate(oldAnim, simT).pos;         // exactly where the marker stands now (the bay)
    anims.set(id, makeMission({ key, route: assignment, geometry, origin, hospital, patient, from: null, simStart: simT }));
    const starts = loadStarts();
    starts[key] = { t: simT, from: null };
    saveStarts(starts);
    ensureLoop();
  }

  /** The cyan drive-home line of one unit is gone (arrived, re-dispatched, reset). */
  function removeReturnLine(id) {
    const line = returnLines.get(id);
    if (line) returnLayer.removeLayer(line);
    returnLines.delete(id);
  }

  /** One cyan polyline (return_route) per RETURNING unit; every other unit's line is removed at once. */
  function renderReturnLines() {
    const wanted = new Set();
    state.ambulances.forEach(a => {
      const rec = returns.get(a.id);
      if (!isReturning(a) || !rec || rec.route.length < 2) return;
      wanted.add(a.id);
      const existing = returnLines.get(a.id);
      if (existing) { existing.setLatLngs(rec.route); return; }
      const line = L.polyline(rec.route, RETURN_ROUTE_STYLE)
        .bindPopup(() => `<div class="popup"><strong>${esc(a.unit_code)}</strong> <span class="ret-badge">Returning to Base</span><br>Return route to base (OSRM)</div>`)
        .addTo(returnLayer);
      returnLines.set(a.id, line);
    });
    [...returnLines.keys()].forEach(id => { if (!wanted.has(id)) removeReturnLine(id); });
  }

  /**
   * The drive home reached the base on the map: report where the unit is (POST /position: within 30 m of its base the
   * server makes it AVAILABLE), then redraw from the server's truth. A unit the server already freed or re-dispatched is not changed.
   */
  async function reportReturnArrival(id, rec) {
    try {
      let result = null;
      try {
        result = await api(`/api/ambulances/${id}/position`, { method: "POST", body: { lat: rec.base[0], lon: rec.base[1] }, timeoutMs: 15000 });
      } catch (error) {
        if (error.status !== 409 && error.status !== 404) return;      // the next frame retries in a few seconds
      }
      await refreshState();
      if (result && result.arrived && !state.busy) setStatus(`${rec.unitCode} arrived at base and is now available.`, "ok");
    } catch (_) { /* the next refresh repairs the picture */ }
  }

  const arriving = new Set();                           // units whose arrival is being reported right now

  /** Repairs a unit an older server left BUSY with no incident: POST /api/ambulances/{id}/arrived_base, then redraw from the server's truth. */
  async function reportArrival(id, anim) {
    if (arriving.has(id)) return;
    arriving.add(id);
    try {
      let result = null;
      try {
        result = await api(`/api/ambulances/${id}/arrived_base`, { method: "POST", timeoutMs: 15000 });
      } catch (error) {
        if (error.status !== 409 && error.status !== 404) {
          // Server or network trouble: the unit waits at its base and the report is repeated shortly.
          setTimeout(() => { arriving.delete(id); if (!anim || anims.get(id) === anim) reportArrival(id, anim); }, 4000);
          return;
        }
      }
      if (!anim || anims.get(id) === anim) anims.delete(id);
      try { await refreshState(); } catch (_) { /* the next refresh repairs the picture */ }
      if (result && !result.already_available && !state.busy) {
        setStatus(`${result.unit_code} arrived at base and is now available.`, "ok");
      }
    } finally {
      arriving.delete(id);
    }
  }

  /** Reset: stop everything; the next redraw puts every unit back on its database coordinates. */
  function stopAllAnimations() {
    if (frameId !== null) cancelAnimationFrame(frameId);
    frameId = null;
    anims.clear();
    returns.clear();
    handoff.clear();
    [...returnLines.keys()].forEach(removeReturnLine);
    finished.clear();
    arriving.clear();
    state.boardFocusId = null;               // ids start again at 1 after a reset
    saveStarts({});
    resetEmergencyHudState();
  }

  // ------------------------------------------------------------------ small UI helpers

  function setStatus(message, kind) {
    const line = el("statusLine");
    line.textContent = message;
    line.className = "status-line" + (kind ? " " + kind : "");
  }

  function setBusy(busy) {
    state.busy = busy;
    ["runBtn", "urgentBtn", "randomBtn", "resetBtn", "refreshBtn", "testRouteBtn"].forEach(id => { el(id).disabled = busy; });
    el("initialCountSlider").disabled = busy;      // locked while a request runs
  }

  /** Runs one long action at a time and shows its progress and any error in the status line. */
  async function guarded(message, work) {
    if (state.busy) return;
    setBusy(true);
    setStatus(message);
    try {
      await work();
    } catch (error) {
      setStatus(error.message, "err");
      await showBlockingPlan(error);
    } finally {
      setBusy(false);
    }
  }

  /** The server refuses a new plan while another waits (409). Show that plan so the operator can decide it. */
  async function showBlockingPlan(error) {
    if (error.status !== 409) return;
    try {
      const list = await api("/api/plans");
      const waiting = list.plans.find(p => p.status === "WAITING_FOR_APPROVAL");
      if (waiting && (!state.plan || state.plan.plan_id !== waiting.plan_id)) {
        await openPlan(waiting.plan_id);
        revealPlanDrawer();
      }
    } catch (_) { /* the error message is already shown */ }
  }

  // ------------------------------------------------------------------ units and hospitals

  /** One call returns the whole picture; the map is then redrawn from it. The camera is never touched. */
  let refreshSeq = 0, appliedSeq = 0;
  let refreshInflight = 0;
  async function refreshState() {
    const seq = ++refreshSeq;
    refreshInflight++;
    let data;
    try { data = await api(`/api/state?speed=${encodeURIComponent(clock.speed)}`); } finally { refreshInflight--; }   // ?speed= keeps the server's pace in step
    if (seq < appliedSeq) return;            // a newer read already drew the page: an older answer must never overwrite it
    appliedSeq = seq;
    state.ambulances = data.ambulances;
    state.hospitals = data.hospitals;
    state.incidents = data.incidents;
    state.activeRoutes = data.active_routes;
    state.waitingPlans = data.waiting_plans;
    state.routesPending = data.routes_pending;
    computeDisplayPositions();
    syncAnimations();                        // before drawing, so markers are created where they belong
    renderHospitals();
    renderAmbulances();
    renderOverlay();
    renderReturnLines();
    renderBoard();                           // after renderOverlay: the rows can open the pins it just created
    markCompletedAssignments();
    markDeferredRows();
    applyMarkerLooks();
    ensureLoop();
  }

  /** While any unit is RETURNING the server moves it, so the page re-reads /api/state now and then (and picks up AVAILABLE / BUSY). */
  setInterval(() => {
    if (document.hidden || refreshInflight || !state.ambulances.some(isReturning)) return;
    refreshState().catch(() => { /* transient: the next tick tries again */ });
  }, RETURN_POLL_MS);

  function renderAmbulances() {
    const counts = { free: 0, returning: 0, busy: 0 };
    const live = new Set();
    const simT = simNow();
    const wall = Date.now();
    state.ambulances.forEach(a => {
      live.add(a.id);
      const kind = unitKind(a);
      counts[kind]++;
      const anim = anims.get(a.id);
      const drive = isReturning(a) ? returns.get(a.id) : null;
      // BUSY: the mission (a unit sent on mid-drive starts from where it was, never from its base). RETURNING: the live
      // point on the road home. AVAILABLE: its base.
      const position = anim ? evaluate(anim, simT).pos : drive ? returnPosAt(drive, wall) : isReturning(a) ? livePoint(a) : shownAt(`a${a.id}`, a.lat, a.lon);
      const sig = `${a.unit_code}|${a.status}|${a.current_esi_level}`;
      const entry = ambMarkers.get(a.id);
      if (entry && entry.sig === sig) { entry.marker.setLatLng(position); return; }   // unchanged: keep the marker (and any open popup)
      if (entry) ambulancesLayer.removeLayer(entry.marker);
      const baseZ = kind === "busy" ? 0 : kind === "returning" ? 150 : 100;
      // Tooltip and popup are functions of the unit's id: they read the live mission (phase, countdown) every
      // time they open or tick, so they never show stale text.
      const marker = badgeMarker(position, badge.ambulance(a.unit_code, kind), { zIndexOffset: baseZ })
        .bindPopup(() => ambulancePopup(a.id), { minWidth: 205 })
        .addTo(ambulancesLayer);
      tooltip(marker, () => ambulanceTip(a.id));
      ambMarkers.set(a.id, { marker, sig, baseZ });
    });
    ambMarkers.forEach((entry, id) => {
      if (!live.has(id)) { ambulancesLayer.removeLayer(entry.marker); ambMarkers.delete(id); }
    });
    el("availCount").textContent = counts.free;           // AVAILABLE: parked at its base
    el("returningCount").textContent = counts.returning;  // RETURNING: driving home, still dispatchable
    el("busyCount").textContent = counts.busy;            // BUSY: serving an incident
  }

  function renderHospitals() {
    hospitalsLayer.clearLayers();
    let beds = 0;
    state.hospitals.forEach(h => {
      const icu = Boolean(h.has_icu);
      if (icu) beds += h.icu_beds_available;
      // ICU hospitals ride on top so no unit or incident can hide them.
      const marker = badgeMarker(shownAt(`h${h.id}`, h.lat, h.lon), badge.hospital(icu, h.icu_beds_available, h.level), { zIndexOffset: icu ? 1000 : 400 })
        .bindPopup(`<div class="popup"><strong>${esc(h.name)}</strong><br>Level: ${esc(h.level)}<br>
          ${icu ? `ICU: Yes (${esc(h.icu_beds_available)} beds available)` : "ICU: No"}</div>`)
        .addTo(hospitalsLayer);
      tooltip(marker, `<bdi>${esc(h.name)}</bdi> · L${esc(h.level)}${icu ? ` · ICU: ${esc(h.icu_beds_available)} beds` : ""}`);
    });
    el("icuBedCount").textContent = beds;
    el("hospitalCount").textContent = state.hospitals.length;
  }

  // ------------------------------------------------------------------ plan overlay on the map

  /** Draws EVERY incident and EVERY active route from the server state. Never moves the camera. */
  function renderOverlay() {
    incidentsLayer.clearLayers();
    incMarkers.clear();
    routesLayer.clearLayers();

    const ambById = new Map(state.ambulances.map(a => [a.id, a]));
    const hospById = new Map(state.hospitals.map(h => [h.id, h]));
    const incById = new Map(state.incidents.map(i => [i.id, i]));
    const startOf = unit => livePoint(unit);       // a RETURNING unit sets off from where it is on the road home, not from its base
    const routeByIncident = new Map(state.activeRoutes.map(r => [r.incident_id, r]));

    // What the plans that still wait for a human propose (nothing is dispatched yet).
    const proposalByIncident = new Map();
    const deferralByIncident = new Map();
    const proposals = [];
    state.waitingPlans.forEach(p => {
      p.assignments.forEach(a => { proposalByIncident.set(a.incident_id, a); proposals.push(a); });
      p.deferrals.forEach(d => deferralByIncident.set(d.incident_id, d));
    });

    // Finished cases leave the map at once: only ASSIGNED, PENDING and DEFERRED incidents get a pin.
    // Filtered prank / non-medical calls never get one (they are listed in the side panel only).
    // (Every redraw starts from clearLayers(), so a pin and any popup it had open disappear together.)
    state.incidents.filter(inc => inc.status !== "COMPLETED" && !isFilteredIncident(inc)).forEach(inc => {
      const route = routeByIncident.get(inc.id);
      const proposal = proposalByIncident.get(inc.id);
      const waitingDeferral = deferralByIncident.get(inc.id);
      const deferred = inc.status === "DEFERRED" || Boolean(waitingDeferral);

      let outcome = "";
      if (route) {
        outcome = `<strong>${esc(route.unit_code)}</strong> ← ${esc(route.hospital_name)}<br>Unit ETA: ${minutes(route.eta_to_incident_min)} min, then hospital: ${minutes(route.eta_to_hospital_min)} min${route.from_returning ? "<br>Dispatched while returning to base" : ""}`;
      } else if (proposal) {
        outcome = `<strong>Proposed (awaiting approval):</strong> ${esc(proposal.unit_code)} ← ${esc(proposal.hospital_name)}`;
      } else if (deferred) {
        outcome = `<strong>Deferred:</strong> <span class="text">${esc(inc.deferral_reason || (waitingDeferral && waitingDeferral.reason) || "")}</span>`;
      } else if (inc.status === "PENDING") {
        outcome = "Awaiting dispatch";
      } else if (inc.status === "COMPLETED") {
        outcome = "Completed";
      }

      const pin = badgeMarker(shownAt(`i${inc.id}`, inc.lat, inc.lon), badge.incident(inc.esi_level, deferred), { zIndexOffset: 300 + (6 - (inc.esi_level || 5)) * 20 })
        .bindPopup(`<div class="popup"><strong>Incident #${esc(inc.id)}</strong> · ESI ${esc(inc.esi_level ?? "?")}${inc.requires_icu ? " · ICU" : ""}
        <div class="text">${esc(inc.raw_text)}</div>
        ${inc.clinical_summary ? `<div class="text"><em>${esc(inc.clinical_summary)}</em></div>` : ""}${outcome}</div>`)
        .addTo(incidentsLayer);
      incMarkers.set(inc.id, pin);
      tooltip(pin, `Incident #${esc(inc.id)} · ESI ${esc(inc.esi_level ?? "?")}${ESI_LABEL[inc.esi_level] ? ` — ${ESI_LABEL[inc.esi_level]}` : ""}${deferred ? " · Deferred" : ""}`);
    });

    // A unit keeps one colour on every redraw, whatever other routes exist.
    const colorOf = routeColor;

    state.activeRoutes.forEach(r => {
      const road = r.route_geometry && r.route_geometry.length > 1;
      let points = r.route_geometry;
      if (!road) {                                   // road path not attached yet (or OSRM was down)
        const unit = ambById.get(r.ambulance_id), inc = incById.get(r.incident_id), hospital = hospById.get(r.hospital_id);
        if (!unit || !inc || !hospital) return;
        points = [midRouteOrigin(r, null) || startOf(unit), [inc.lat, inc.lon], [hospital.lat, hospital.lon]];
      }
      L.polyline(points, road
        ? { color: colorOf(r.ambulance_id), weight: 4, opacity: 0.9 }
        : { color: colorOf(r.ambulance_id), weight: 3, opacity: 0.8, dashArray: "6 8" })
        .bindPopup(`<div class="popup"><strong>${esc(r.unit_code)}</strong> ← Incident #${esc(r.incident_id)} ← ${esc(r.hospital_name)}<br>
          ${road ? "Actual road route (OSRM)" : "Straight-line route; will snap to the road when OSRM data arrives"}${r.from_returning ? "<br>Starts from the unit's position while returning (not from base)" : ""}</div>`)
        .addTo(routesLayer);
    });

    proposals.forEach(a => {
      const unit = ambById.get(a.ambulance_id), inc = incById.get(a.incident_id), hospital = hospById.get(a.hospital_id);
      if (!unit || !inc || !hospital) return;
      L.polyline([startOf(unit), [inc.lat, inc.lon], [hospital.lat, hospital.lon]],
        { color: colorOf(a.ambulance_id), weight: 3, opacity: 0.8, dashArray: "6 8" })
        .bindPopup(`<div class="popup"><strong>${esc(a.unit_code)}</strong> ← Incident #${esc(a.incident_id)} ← ${esc(a.hospital_name)}<br>
          Proposed straight-line route; will be drawn on the road after approval</div>`)
        .addTo(routesLayer);
    });
  }

  // ------------------------------------------------------------------ plan card

  function renderPlanCard(plan) {
    const body = el("planBody");
    if (!plan) {
      body.innerHTML = '<p class="empty-hint">No plan yet. Press “Dispatch Agent” to create a plan.</p>';
      return;
    }
    const s = plan.summary;
    const waiting = plan.status === "WAITING_FOR_APPROVAL";
    const refEsi = new Map(plan.incidents.map(i => [i.ref, i.esi_level]));
    const rawOf = new Map(plan.incidents.map(i => [i.ref, i.raw_text]));
    const filteredCalls = plan.filtered_calls || [];      // rejected prank / non-medical calls: never part of plan.deferrals
    const waitingCases = plan.deferrals;

    const lines = [];
    if (plan.warnings.length) {
      lines.push(`<h3>Warnings</h3><ul>${plan.warnings.map(w => `<li class="warn-line ltr">${esc(w)}</li>`).join("")}</ul>`);
    }
    if (plan.preemptions.length) {
      lines.push(`<h3>Unit Preemptions</h3><ul>${plan.preemptions.map(p =>
        `<li>Unit ${esc(p.ambulance_id)} preempted from incident ${esc(p.incident_id)}${p.preempted_incident ? ` (ESI ${esc(p.preempted_incident.esi_level)})` : ""}</li>`).join("")}</ul>`);
    }
    lines.push(`<h3>Dispatched (${plan.assignments.length})</h3><ul>${plan.assignments.map(a =>
      `<li data-incident-id="${esc(a.incident_id)}">${esc(a.incident_ref)} ${esiTag(refEsi.get(a.incident_ref))} ← ${esc(a.unit_code)} ← ${esc(a.hospital_name)} · ${minutes(a.eta_to_incident_min)}+${minutes(a.eta_to_hospital_min)} min</li>`).join("")}</ul>`);
    if (waitingCases.length) {
      lines.push(`<h3>Deferred (${waitingCases.length})</h3><ul>${waitingCases.map(d =>
        `<li data-deferred-id="${esc(d.incident_id)}">${esc(d.incident_ref)} ${esiTag(refEsi.get(d.incident_ref))}<span class="def-reason"> — <span class="ltr">${esc(d.reason)}</span></span></li>`).join("")}</ul>`);
    }
    if (filteredCalls.length) {
      // No data-deferred-id: these rows are final and are never updated into «Dispatched».
      lines.push(`<h3>Rejected Calls — Hoax / Non-Medical (${filteredCalls.length})</h3><ul>${filteredCalls.map(d =>
        `<li class="filtered-call">${esc(d.incident_ref)} ${noneTag()} <span class="muted">(rejected, no unit, not shown on map)</span>
          ${rawOf.get(d.incident_ref) ? `<div class="muted ltr">${esc(rawOf.get(d.incident_ref))}</div>` : ""}<span class="def-reason ltr">${esc(d.reason)}</span></li>`).join("")}</ul>`);
    }

    let routeNote = "";
    if (plan.status === "APPROVED") {
      routeNote = plan.routes_ready
        ? '<p class="muted">Displayed lines are actual OSRM road routes.</p>'
        : '<p class="muted">Drawing road routes on the map…</p>';
    }

    // Alternative plan: a compact collapsed header (QR + action button stay in view); an opened drawer survives re-renders.
    const replanNote = plan.replaces_plan_id ? replanNoteHtml(plan, {
      description: plan.forced_medical_override ? "Human override of hoax filter — alternative plan with medical triage (rejecting it again cancels the override)"
        : plan.neutral_retriage ? "Neutral re-triage (Gemini) after rejection — alternative plan"
        : "Previous plan rejected — alternative plan generated automatically",
      open: replanWasOpen(body, plan.plan_id),
    }) : "";

    body.innerHTML = `
      <div class="plan-head"><span class="plan-id ltr">${esc(plan.plan_id)}</span><span id="planBadge" class="badge"></span></div>
      <div class="plan-counts">
        <div class="count-box"><div class="num">${esc(s.incidents)}</div><div class="lbl">Incidents</div></div>
        <div class="count-box"><div class="num">${esc(s.dispatched)}</div><div class="lbl">Dispatched</div></div>
        <div class="count-box"><div class="num">${esc(waitingCases.length)}</div><div class="lbl">Deferred</div></div>
        <div class="count-box"><div class="num">${esc(s.preempted)}</div><div class="lbl">Preempted</div></div>
      </div>
      ${replanNote}
      ${waiting ? `<div class="plan-qr">
        <div class="qr-frame"><img src="${esc(url(`/api/plans/${encodeURIComponent(plan.plan_id)}/qr`))}" alt="QR code for the approval page" width="150" height="150" /></div>
        <div class="muted">Scan the code with your phone to review and approve the plan</div>
        <div class="plan-url ltr">${esc(plan.approval_url)}</div>
      </div>` : ""}
      <a class="btn btn-primary btn-block" href="approval.html?plan_id=${encodeURIComponent(plan.plan_id)}">Open Review &amp; Approval Page</a>
      ${routeNote}
      <div class="plan-lists">${lines.join("")}</div>`;
    statusBadge(el("planBadge"), plan.status);
    markCompletedAssignments();
    markDeferredRows();
  }

  /**
   * Keeps every row of the Deferred list in step with the live incident (from /api/state), updating in place:
   * DEFERRED -> the original reason; ASSIGNED -> «Dispatched (AMB-XX)»; COMPLETED -> «Completed ✓».
   */
  function markDeferredRows() {
    const live = new Map(state.incidents.map(i => [String(i.id), i]));
    const units = new Map(state.ambulances.map(a => [a.id, a.unit_code]));
    el("planBody").querySelectorAll("li[data-deferred-id]").forEach(li => {
      const inc = live.get(li.dataset.deferredId);
      const status = inc ? inc.status : "DEFERRED";
      const reason = li.querySelector(".def-reason");
      let pill = li.querySelector(".state-pill");
      let kind = "", text = "";
      if (status === "ASSIGNED") {
        const code = units.get(inc.assigned_ambulance_id);
        kind = "assigned-pill";
        text = `Dispatched${code ? ` (<bdi class="ltr">${esc(code)}</bdi>)` : ""}`;
      } else if (status === "COMPLETED") {
        kind = "done-pill";
        text = "Completed ✓";
      }
      if (reason) reason.hidden = status !== "DEFERRED";     // the deferral reason only applies while it is deferred
      li.classList.toggle("is-done", status === "COMPLETED");
      if (!kind) { if (pill) pill.remove(); return; }
      if (!pill) {
        li.insertAdjacentHTML("beforeend", ' <span class="state-pill"></span>');
        pill = li.querySelector(".state-pill");
      }
      const className = `state-pill ${kind}`;
      if (pill.className !== className) pill.className = className;
      if (pill.innerHTML !== text) pill.innerHTML = text;
    });
  }

  /** Puts a green «Completed ✓» pill on every assignment row of the plan card whose incident is COMPLETED (live, from /api/state). */
  function markCompletedAssignments() {
    const done = new Set(state.incidents.filter(i => i.status === "COMPLETED").map(i => String(i.id)));
    el("planBody").querySelectorAll("li[data-incident-id]").forEach(li => {
      const pill = li.querySelector(".done-pill");
      const finished = done.has(li.dataset.incidentId);
      if (finished && !pill) li.insertAdjacentHTML("beforeend", ' <span class="done-pill">Completed ✓</span>');
      else if (!finished && pill) pill.remove();
      li.classList.toggle("is-done", finished);
    });
  }

  // The sidebar card follows one plan (the latest); the map always shows the whole state.
  async function openPlan(planId) {
    state.plan = await api(`/api/plans/${encodeURIComponent(planId)}`);
    state.rejectedAt = null;
    await refreshState();                    // units, beds, every incident and every route
    renderPlanCard(state.plan);
    startPolling();
  }

  // The operator approves on another device (phone), so keep watching the plan until it is decided
  // and, after approval, until the road paths have been attached by the server.
  function startPolling() {
    stopPolling();
    state.timer = setInterval(pollPlan, 3000);
  }

  function stopPolling() {
    if (state.timer) clearInterval(state.timer);
    state.timer = null;
  }

  async function pollPlan() {
    const current = state.plan;
    if (!current || state.polling || state.busy || document.hidden) return;
    // A rejection on the phone is followed, a moment later, by the alternative plan the server builds: keep
    // watching (up to 90 s) until it exists. Opening an old rejected plan never waits.
    const awaitingAlternative = current.status === "REJECTED" && !current.alternative_plan_id
      && state.rejectedAt !== null && Date.now() - state.rejectedAt < 90000;
    const settled = current.status === "REJECTED" ? !awaitingAlternative : (current.status === "APPROVED" && current.routes_ready);
    if (settled && !state.routesPending) {       // routesPending: an older approved plan may still be fetching road paths
      stopPolling();
      return;
    }
    state.polling = true;
    try {
      const fresh = await api(`/api/plans/${encodeURIComponent(current.plan_id)}`, { timeoutMs: 10000 });
      if (fresh.status === "REJECTED" && current.status !== "REJECTED") state.rejectedAt = Date.now();
      if (fresh.status === "REJECTED" && fresh.alternative_plan_id) {
        // The supervisor rejected this plan: show the alternative (new plan id, new QR, new dashed routes on the map).
        await openPlan(fresh.alternative_plan_id);
        setStatus(`🔄 Previous plan rejected — alternative plan generated automatically: ${state.plan.plan_id}. Awaiting operator approval.`, "warn");
        return;
      }
      const changed = fresh.status !== current.status || fresh.routes_ready !== current.routes_ready;
      if (changed || state.routesPending) {
        state.plan = fresh;
        await refreshState();
        renderPlanCard(fresh);
        if (fresh.status !== current.status) {
          setStatus(fresh.status === "APPROVED"
            ? `Plan ${fresh.plan_id} approved: units are now en route.`
            : `Plan ${fresh.plan_id} rejected. No units were moved.`, fresh.status === "APPROVED" ? "ok" : "warn");
        }
      }
    } catch (_) { /* transient: the next tick tries again */ }
    finally { state.polling = false; }
  }


  // ------------------------------------------------------------------ live all-incidents board (All Incidents)
  // One row per incident of the session, straight from GET /api/state. It is redrawn by the same refreshState() that
  // redraws the map, so a case moves Deferred -> Dispatched -> Completed on its own. The chosen tab and the scroll position survive
  // every redraw (the list is only rewritten when its HTML really changed). The database word for "dispatched" is
  // ASSIGNED; the board calls it Dispatched. The ETA of a dispatched row is a ticking countdown fed by the animation loop.

  // BOARD START (the Node self-test extracts everything down to BOARD END)
  const BOARD_FOCUS_ZOOM = 15;
  const BOARD_TABS = ["all", "dispatched", "deferred", "completed", "prank"];
  const BOARD_STATUS = {
    dispatched: { label: "Dispatched", cls: "st-dispatched" },
    deferred: { label: "Deferred", cls: "st-deferred" },
    completed: { label: "Completed", cls: "st-completed" },
    prank: { label: "Hoax", cls: "st-prank" },
    pending: { label: "Pending Approval", cls: "st-pending" },     // triaged, its plan still waits for the human (all tab only)
  };
  let boardHtml = null;                      // what the list shows now: an identical redraw is skipped (keeps scroll and hover)
  let boardAlertsLast = null;                // same idea for the alerts block above the list

  // Thresholds of the security alerts (display only; they never influence dispatching).
  const ALERT_ICU_LOW = 2;                   // total free ICU beds at or below this -> warning
  const ALERT_DEFERRED_MANY = 3;             // this many waiting cases or more -> backlog warning

  /** The board tab an incident belongs to. A case a waiting plan proposes to defer already counts as deferred (like the map). */
  function boardKind(inc, proposedDeferral) {
    if (isFilteredIncident(inc)) return "prank";
    if (inc.status === "COMPLETED") return "completed";
    if (inc.status === "ASSIGNED") return "dispatched";
    if (inc.status === "DEFERRED" || proposedDeferral) return "deferred";
    return "pending";
  }

  /** Rows (newest first) and the live tab counters. Pure: only reads its arguments. */
  function boardModel(incidents, waitingPlans) {
    const proposedDeferral = new Map(), proposals = new Map();      // incident id -> the reason the waiting plan gives
    (waitingPlans || []).forEach(p => {
      (p.deferrals || []).forEach(d => proposedDeferral.set(d.incident_id, d.reason));
      (p.assignments || []).forEach(a => proposals.set(a.incident_id, a));
    });
    const rows = (incidents || []).map(inc => ({ inc, kind: boardKind(inc, proposedDeferral.has(inc.id)), proposal: proposals.get(inc.id),
                                                  proposedReason: proposedDeferral.get(inc.id) }))
      .sort((a, b) => b.inc.id - a.inc.id);
    const counts = { all: rows.length, dispatched: 0, deferred: 0, completed: 0, prank: 0 };
    rows.forEach(r => { if (r.kind in counts) counts[r.kind] += 1; });
    return { rows, counts };
  }

  /** Live capacity read from the state: dispatchable = AVAILABLE + RETURNING (a returning unit can still be sent out). */
  function boardCapacity(ambulances, hospitals) {
    const units = ambulances || [], hosps = hospitals || [];
    const count = s => units.filter(a => a && a.status === s).length;
    const icuHosps = hosps.filter(h => h && Number(h.has_icu) === 1);
    const icuBeds = icuHosps.reduce((sum, h) => sum + (Number(h.icu_beds_available) || 0), 0);
    return {
      known: units.length > 0,
      total: units.length, free: count("AVAILABLE"), returning: count("RETURNING"), busy: count("BUSY"),
      dispatchable: count("AVAILABLE") + count("RETURNING"),
      icuHosps, icuBeds,
      icuFull: icuHosps.filter(h => !(Number(h.icu_beds_available) > 0)),
    };
  }

  /**
   * Why a case is deferred. Order of trust: (1) the reason stored by the server (incidents.deferral_reason),
   * (2) the reason of the waiting plan that proposes the deferral, (3) a reason derived from the live state.
   * Returns { text, derived }; derived = true when no reason was recorded and the text is inferred.
   */
  function deferralReason(inc, proposedReason, ambulances, hospitals) {
    const stored = String(inc.deferral_reason || "").trim() || String(proposedReason || "").trim();
    if (stored) return { text: stored, derived: false };
    const cap = boardCapacity(ambulances, hospitals);
    const why = [];
    if (cap.known && cap.dispatchable === 0) why.push(`No ambulance units currently available (${cap.busy} of ${cap.total} busy)`);
    if (cap.icuHosps.length && Number(inc.requires_icu) === 1 && cap.icuBeds === 0) why.push("No ICU beds available and the case requires one");
    if (!why.length) {
      why.push(cap.known
        ? `No explicit reason recorded; incident awaits unit allocation by acuity priority (currently available: ${cap.dispatchable})`
        : "No explicit reason recorded; incident awaits an available unit");
    }
    return { text: why.join(" · "), derived: true };
  }

  /**
   * Security / operational alerts from the live state. Pure. Each alert: { level: "critical"|"warn", text }.
   * `rows` is boardModel().rows; a case a waiting plan proposes to defer already counts as deferred.
   */
  function boardAlerts(rows, ambulances, hospitals) {
    const cap = boardCapacity(ambulances, hospitals);
    const out = [];
    if (cap.known) {
      if (cap.dispatchable === 0) {
        out.push({ level: "critical", text: `No ambulance units available — all units (${cap.total}) are busy.` });
      } else if (cap.free === 0) {
        out.push({ level: "warn", text: `All units busy; ${cap.returning} returning to base and still dispatchable.` });
      } else if (cap.dispatchable === 1) {
        out.push({ level: "warn", text: "Only one ambulance unit available for dispatch." });
      }
    }
    if (cap.icuHosps.length) {
      if (cap.icuBeds === 0) {
        out.push({ level: "critical", text: "ICU beds exhausted at all hospitals." });
      } else {
        if (cap.icuBeds <= ALERT_ICU_LOW) out.push({ level: "warn", text: `ICU beds near capacity: only ${cap.icuBeds} remaining.` });
        if (cap.icuFull.length) {
          out.push({ level: "warn", text: "Hospitals with no ICU beds:", names: cap.icuFull.map(h => h.name) });
        }
      }
    }
    const waiting = (rows || []).filter(r => r.kind === "deferred");
    const critical = waiting.filter(r => Number(r.inc.esi_level) <= 2);
    if (critical.length) out.push({ level: "critical", text: `${critical.length} critical incident(s) (ESI 1–2) deferred awaiting a unit.` });
    const needIcu = waiting.filter(r => Number(r.inc.requires_icu) === 1);
    if (needIcu.length && cap.icuHosps.length && cap.icuBeds === 0) {
      out.push({ level: "critical", text: `${needIcu.length} deferred incident(s) require ICU with no beds available.` });
    }
    if (waiting.length >= ALERT_DEFERRED_MANY) out.push({ level: "warn", text: `Deferred backlog: ${waiting.length} incidents.` });
    return out;
  }

  function boardAlertsHtml(alerts) {
    const rank = { critical: 0, warn: 1 };
    const list = alerts.slice().sort((a, b) => rank[a.level] - rank[b.level]);
    const crit = list.filter(a => a.level === "critical").length;
    const head = `<div class="ba-head"><span class="ba-title"><span aria-hidden="true">⚠</span> Security Alerts</span>`
      + (list.length ? `<span class="ba-count${crit ? " is-critical" : ""}">${list.length}</span>` : "") + `</div>`;
    if (!list.length) {
      return `<div class="ba-box ba-clear">${head}<div class="ba-ok">✓ No alerts — resources currently sufficient.</div></div>`;
    }
    const items = list.map(a => {
      const text = esc(a.text) + (a.names ? " " + a.names.map(n => `<bdi>${esc(n)}</bdi>`).join(", ") : "");
      return `<li class="ba-item ba-${a.level}"><span class="ba-badge">${a.level === "critical" ? "Critical" : "Warning"}</span><span class="ba-text">${text}</span></li>`;
    }).join("");
    return `<div class="ba-box${crit ? " has-critical" : ""}">${head}<ul class="ba-list">${items}</ul></div>`;
  }

  function boardRowHtml(row, focusId, ambulances, hospitals) {
    const { inc, kind, proposal } = row;
    const st = BOARD_STATUS[kind];
    const level = Number(inc.esi_level);
    const badgeHtml = kind === "prank" ? noneTag()
      : `<span class="esi-tag esi-${level >= 1 && level <= 5 ? level : 0}">ESI ${esc(inc.esi_level ?? "?")}</span>`;
    const idHtml = inc.ref ? `<bdi>${esc(inc.ref)}</bdi><small class="br-dbid">#${esc(inc.id)}</small>` : `<bdi>#${esc(inc.id)}</bdi>`;

    let route;
    if ((kind === "dispatched" || kind === "completed") && inc.assigned_unit_code) {
      route = `<span class="br-path"><bdi class="ltr">${esc(inc.assigned_unit_code)} ➔ ${esc(inc.assigned_hospital_name || "—")}</bdi></span>`
        + (kind === "dispatched" ? `<span class="br-eta" data-eta="${esc(inc.id)}" title="Mission time remaining"></span>` : "");
    } else if (kind === "pending" && proposal) {
      route = `<span class="br-path"><bdi class="ltr">${esc(proposal.unit_code)} ➔ ${esc(proposal.hospital_name || "—")}</bdi> <span class="br-note">(proposed)</span></span>`;
    } else {
      const note = { deferred: "Awaiting available unit", prank: "No ambulance · non-medical call", pending: "Awaiting operator approval",
                     dispatched: "Awaiting unit details", completed: "Handover complete" }[kind];
      route = `<span class="br-path br-note">${note}</span>`;
    }
    let reasonHtml = "";
    if (kind === "deferred") {
      const why = deferralReason(inc, row.proposedReason, ambulances, hospitals);
      reasonHtml = `<div class="br-reason${why.derived ? " is-derived" : ""}"><span class="br-reason-lbl">Deferral reason:</span> `
        + `<span class="br-reason-txt" dir="auto">${esc(why.text)}</span>`
        + (why.derived ? ` <small class="br-reason-tag" title="Server sent no reason; inferred from current state">(inferred)</small>` : "") + `</div>`;
    }
    return `<div class="board-row ${st.cls}${inc.id === focusId ? " is-focused" : ""}" role="button" tabindex="0" data-incident-id="${esc(inc.id)}">`
      + `<div class="br-top"><span class="br-id">${idHtml}</span>${badgeHtml}<span class="br-status ${st.cls}">${st.label}</span></div>`
      + `<div class="br-route">${route}</div>`
      + `<div class="br-text" dir="auto" title="${esc(inc.raw_text)}">${esc(inc.raw_text)}</div>${reasonHtml}</div>`;
  }
  // BOARD END

  // ------------------------------------------------------------------ on-map emergency HUD (bell, toast, drawer & vignette)

  let emgDrawerOpen = false;
  let emgMuted = false;
  let emgToastTimer = null;
  let emgLastAlertSig = "";
  let emgLastDanger = false;

  /** Plays a clear EMS dispatch console chime so nearby operators notice an alert without a harsh siren. */
  function playSoftAlertChime(isDanger) {
    if (emgMuted) return;
    try {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtx) return;
      const ctx = new AudioCtx();
      if (ctx.state === "suspended") ctx.resume().catch(() => {});
      const now = ctx.currentTime;

      // Control-room dispatch cadence: crisp two-tone chime for warnings, double-cadence chime for critical danger
      const steps = isDanger
        ? [
            { freq: 880.00, delay: 0.00, dur: 0.16 },
            { freq: 1174.66, delay: 0.14, dur: 0.20 },
            { freq: 880.00, delay: 0.44, dur: 0.16 },
            { freq: 1174.66, delay: 0.58, dur: 0.26 },
          ]
        : [
            { freq: 659.25, delay: 0.00, dur: 0.18 },
            { freq: 880.00, delay: 0.16, dur: 0.24 },
          ];
      const peakGain = isDanger ? 0.24 : 0.17;

      steps.forEach(({ freq, delay, dur }) => {
        const start = now + delay;
        const mainOsc = ctx.createOscillator();
        const overtoneOsc = ctx.createOscillator();
        const gain = ctx.createGain();
        const overtoneGain = ctx.createGain();

        // Triangle wave + subtle octave overtone cuts clearly through laptop speakers without sounding harsh
        mainOsc.type = "triangle";
        mainOsc.frequency.setValueAtTime(freq, start);

        overtoneOsc.type = "sine";
        overtoneOsc.frequency.setValueAtTime(freq * 2, start);
        overtoneGain.gain.setValueAtTime(0.28, start);

        gain.gain.setValueAtTime(0.0001, start);
        gain.gain.exponentialRampToValueAtTime(peakGain, start + 0.018);
        gain.gain.exponentialRampToValueAtTime(0.0001, start + dur);

        mainOsc.connect(gain);
        overtoneOsc.connect(overtoneGain);
        overtoneGain.connect(gain);
        gain.connect(ctx.destination);

        mainOsc.start(start);
        overtoneOsc.start(start);
        mainOsc.stop(start + dur + 0.02);
        overtoneOsc.stop(start + dur + 0.02);
      });

      setTimeout(() => { try { ctx.close(); } catch (_) {} }, isDanger ? 1200 : 750);
    } catch (_) { /* ignore autoplay restrictions */ }
  }

  function hideEmergencyToast() {
    if (emgToastTimer) { clearTimeout(emgToastTimer); emgToastTimer = null; }
    const toast = document.getElementById("mapEmergencyToast");
    if (toast) toast.hidden = true;
  }

  function showEmergencyToast(tagText, messageText, isDanger) {
    const toast = document.getElementById("mapEmergencyToast");
    const tagNode = document.getElementById("mapEmergencyToastTag");
    const textNode = document.getElementById("mapEmergencyToastText");
    if (!toast || !tagNode || !textNode) return;
    tagNode.textContent = tagText;
    textNode.textContent = messageText;
    toast.classList.toggle("is-danger", Boolean(isDanger));
    toast.hidden = false;
    if (emgToastTimer) clearTimeout(emgToastTimer);
    emgToastTimer = setTimeout(hideEmergencyToast, 7000);
  }

  function syncEmergencyDrawer() {
    const drawer = document.getElementById("mapEmergencyDrawer");
    const btn = document.getElementById("mapEmergencyBtn");
    if (!drawer || !btn) return;
    drawer.classList.toggle("is-open", emgDrawerOpen);
    drawer.setAttribute("aria-hidden", String(!emgDrawerOpen));
    btn.setAttribute("aria-expanded", String(emgDrawerOpen));
    if (emgDrawerOpen) hideEmergencyToast();
  }

  function resetEmergencyHudState() {
    emgDrawerOpen = false;
    emgLastAlertSig = "";
    emgLastDanger = false;
    hideEmergencyToast();
    syncEmergencyDrawer();
    const vignette = document.getElementById("screenEmergencyVignette");
    if (vignette) vignette.classList.remove("is-active");
  }

  function renderMapEmergencyHud(rows) {
    const hud = document.getElementById("mapEmergencyHud");
    const btn = document.getElementById("mapEmergencyBtn");
    const label = document.getElementById("mapEmergencyLabel");
    const badgeNode = document.getElementById("mapEmergencyBadge");
    const drawer = document.getElementById("mapEmergencyDrawer");
    const drawerTag = document.getElementById("mapEmgDrawerTag");
    const drawerTitle = document.getElementById("mapEmgDrawerTitle");
    const hintNode = document.getElementById("mapEmergencyActionHint");
    const listNode = document.getElementById("mapEmergencyList");
    const statsNode = document.getElementById("mapEmergencyStats");
    const vignette = document.getElementById("screenEmergencyVignette");
    if (!hud || !btn || !drawer) return;

    const loaded = state.ambulances.length > 0 || state.hospitals.length > 0;
    if (!loaded) { hud.hidden = true; return; }
    hud.hidden = false;

    const cap = boardCapacity(state.ambulances, state.hospitals);
    const baseAlerts = boardAlerts(rows, state.ambulances, state.hospitals).slice();

    // Surface unapproved critical (ESI 1-2) plans immediately so sudden emergencies trigger the HUD
    const waitingCritical = (state.waitingPlans || []).reduce((sum, p) => {
      const count = (p.incidents || []).filter(i => !isFilteredIncident(i) && Number(i.esi_level) <= 2).length;
      return sum + count;
    }, 0);
    if (waitingCritical > 0) {
      baseAlerts.unshift({
        level: "critical",
        text: waitingCritical === 1
          ? "Critical emergency incident (ESI 1–2) awaiting your immediate approval!"
          : `${waitingCritical} critical emergency incidents (ESI 1–2) awaiting your immediate approval!`,
      });
    }
    if (cap.known && cap.dispatchable === 2) {
      baseAlerts.push({ level: "warn", text: "Only 2 ambulances remain available for dispatch — monitor allocation." });
    }

    const rank = { critical: 0, warn: 1 };
    const items = baseAlerts.sort((a, b) => rank[a.level] - rank[b.level]);

    const hasDanger = items.some(i => i.level === "critical")
      || (cap.known && cap.dispatchable <= 1)
      || (cap.icuHosps.length > 0 && cap.icuBeds <= 1);
    const hasWarn = items.length > 0;
    const mode = hasDanger ? "danger" : hasWarn ? "warn" : "calm";

    btn.classList.remove("is-calm", "is-warn", "is-danger");
    btn.classList.add(`is-${mode}`);
    drawer.classList.remove("is-calm", "is-warn", "is-danger");
    drawer.classList.add(`is-${mode}`);
    if (vignette) vignette.classList.toggle("is-active", hasDanger);

    label.textContent = hasDanger ? "Critical Surge" : hasWarn ? "Warning" : "Nominal";
    badgeNode.hidden = !hasWarn;
    if (hasWarn) badgeNode.textContent = String(items.length);

    if (hasDanger) {
      drawerTag.textContent = "CRITICAL SURGE";
      drawerTitle.textContent = "Critical Emergency Alert — Act Immediately!";
      hintNode.textContent = "Critical strain on units or ICU beds — review incidents immediately.";
    } else if (hasWarn) {
      drawerTag.textContent = "WARNING";
      drawerTitle.textContent = "Resource Shortage Notices";
      hintNode.textContent = "Available resources are low; press the bell to collapse or follow the list.";
    } else {
      drawerTag.textContent = "NOMINAL";
      drawerTitle.textContent = "Emergency &amp; Resource Notices";
      hintNode.textContent = "Sufficient ambulance units and ICU beds are currently available.";
    }

    listNode.innerHTML = items.length
      ? items.map(a => {
          const txt = esc(a.text) + (a.names ? " " + a.names.map(n => `<bdi>${esc(n)}</bdi>`).join(", ") : "");
          return `<li class="${a.level === "critical" ? "is-critical" : ""}"><span>${txt}</span></li>`;
        }).join("")
      : '<li class="is-calm"><span>✓ No emergency notices — situation nominal.</span></li>';

    statsNode.innerHTML = `<span>Ambulances available: <b>${cap.dispatchable}</b> / ${cap.total}</span><span>ICU beds: <b>${cap.icuBeds}</b></span>`;

    const sig = items.map(i => `${i.level}:${i.text}`).join("|");
    if (!items.length) {
      emgLastAlertSig = "";
      emgLastDanger = false;
      hideEmergencyToast();
    } else if (sig !== emgLastAlertSig || (hasDanger && !emgLastDanger)) {
      emgLastAlertSig = sig;
      emgLastDanger = hasDanger;
      if (!emgDrawerOpen) {
        const topText = items[0].text + (items[0].names ? ` (${items[0].names.length})` : "");
        showEmergencyToast(hasDanger ? "DANGER" : "WARNING", topText, hasDanger);
      }
      playSoftAlertChime(hasDanger);
    }
    syncEmergencyDrawer();
  }

  /** Remaining time of the unit's mission for a dispatched row (ticks with the animation); a static estimate before the road path exists. */
  function boardEtaText(incidentId) {
    const route = state.activeRoutes.find(r => r.incident_id === incidentId);
    if (!route) return "";
    const anim = anims.get(route.ambulance_id);
    if (anim && anim.kind === "mission" && anim.incidentId === incidentId) {
      const left = evaluate(anim, simNow()).missionLeft;
      if (Number.isFinite(left)) return `ETA ${mmss(left)}`;
    }
    const total = Number(route.eta_to_incident_min) + Number(route.eta_to_hospital_min);
    return Number.isFinite(total) ? `ETA ~${Math.round(total)} min` : "";
  }

  function tickBoardEtas() {
    el("boardList").querySelectorAll("[data-eta]").forEach(node => {
      const text = boardEtaText(Number(node.dataset.eta));
      if (node.textContent !== text) node.textContent = text;
    });
  }

  function renderBoard(resetScroll = false) {
    const list = el("boardList");
    const { rows, counts } = boardModel(state.incidents, state.waitingPlans);
    BOARD_TABS.forEach(key => {
      const node = document.querySelector(`[data-board-count="${key}"]`);
      if (node && node.textContent !== String(counts[key])) node.textContent = counts[key];
    });
    document.querySelectorAll("#boardTabs .board-tab").forEach(button => {
      const on = button.dataset.filter === state.boardFilter;
      button.classList.toggle("active", on);
      button.setAttribute("aria-selected", String(on));
    });
    const shown = rows.filter(r => state.boardFilter === "all" || r.kind === state.boardFilter);
    const alertsNode = document.getElementById("boardAlerts");      // always the whole picture, whatever tab is chosen
    if (alertsNode) {
      const loaded = state.ambulances.length > 0 || state.hospitals.length > 0;   // before the first /api/state: no false "all clear"
      const ah = loaded ? boardAlertsHtml(boardAlerts(rows, state.ambulances, state.hospitals)) : "";
      if (ah !== boardAlertsLast) { alertsNode.innerHTML = ah; boardAlertsLast = ah; }
    }
    renderMapEmergencyHud(rows);
    const html = shown.length
      ? shown.map(r => boardRowHtml(r, state.boardFocusId, state.ambulances, state.hospitals)).join("")
      : '<div class="empty-hint">No incidents in this tab.</div>';
    if (html !== boardHtml) {
      const top = list.scrollTop;                       // a live update must never throw the operator back to the top
      list.innerHTML = html;
      boardHtml = html;
      list.scrollTop = resetScroll ? 0 : top;
    }
    tickBoardEtas();
  }

  function boardPopupHtml(inc) {
    const kind = boardKind(inc, false);
    const level = kind === "prank" ? "NONE" : `ESI ${esc(inc.esi_level ?? "?")}`;
    const who = inc.assigned_unit_code ? `<br><strong>${esc(inc.assigned_unit_code)}</strong> ➔ ${esc(inc.assigned_hospital_name || "—")}` : "";
    const why = kind === "prank" ? (inc.filter_reason || inc.prank_reason)
      : (kind === "deferred" ? deferralReason(inc, null, state.ambulances, state.hospitals).text : "");
    return `<div class="popup"><strong>Incident ${esc(inc.ref || `#${inc.id}`)}</strong> · ${level} · ${BOARD_STATUS[kind].label}`
      + `<div class="text">${esc(inc.raw_text)}</div>`
      + (inc.clinical_summary ? `<div class="text"><em>${esc(inc.clinical_summary)}</em></div>` : "")
      + `${who}${why ? `<br><span class="text">${esc(why)}</span>` : ""}</div>`;
  }

  /** A row was clicked: fly the map to the incident and open its popup (finished and filtered cases have no pin: a popup is shown at the spot). */
  function focusIncident(id) {
    const inc = state.incidents.find(i => i.id === id);
    if (!inc) return;
    state.boardFocusId = id;
    renderBoard();
    const pin = incMarkers.get(id);
    const target = pin ? pin.getLatLng() : L.latLng(inc.lat, inc.lon);
    const zoom = Math.max(map.getZoom(), BOARD_FOCUS_ZOOM);
    let opened = false;
    const open = () => {
      if (opened) return;
      opened = true;
      map.off("moveend", open);
      const live = incMarkers.get(id);                  // the pin may have been redrawn while the map was moving
      if (live) live.openPopup();
      else L.popup({ maxWidth: 260 }).setLatLng(target).setContent(boardPopupHtml(inc)).openOn(map);
    };
    if (map.getCenter().distanceTo(target) < 3 && map.getZoom() >= zoom) { open(); return; }
    map.on("moveend", open);
    setTimeout(open, 900);                              // the view may not move at all (clamped to the sector): open anyway
    map.setView(target, zoom, { animate: true, duration: 0.6 });
  }

  // ------------------------------------------------------------------ actions

  // ---- run size: how many incidents "Run agent" sends, 1 to 30 ----
  // Nothing here is saved: not in localStorage / sessionStorage, not on the server. `initialCount` lives only in this
  // page's memory, starts at 1 on every load (also when coming back from analytics.html or approval.html) and goes back
  // to 1 after a Reset. Dragging the slider updates the number and the Run label at once, and Run sends exactly that
  // number as ?count=N, so no Reset is ever needed first. The server asks Gemini to write exactly that many fresh reports
  // (ESI 1 to ESI 5) in one batch call; if Gemini is unavailable it falls back to local templates.

  const RANDOM_BATCH_SIZE = 10;                       // the "+10 Random Incidents" button
  const COUNT_MIN = 1, COUNT_MAX = 30;                // must match the slider in index.html and SCENARIO_MAX_COUNT in main.py
  const COUNT_DEFAULT = 1;
  let initialCount = COUNT_DEFAULT;                   // shown on the slider now: a whole number from 1 to 30

  /** "1 incident", "5 incidents": English number agreement for messages. */
  function incidentsText(count) {
    if (count === 1) return "1 incident";
    if (count === 2) return "2 incidents";
    return `${count} incidents`;
  }

  /** Anything the slider gives us -> a whole number from 1 to 30, else null. */
  function normalizeChoice(value) {
    if (value === null || value === undefined || value === "") return null;
    const number = Number(value);
    return Number.isInteger(number) && number >= COUNT_MIN && number <= COUNT_MAX ? number : null;
  }

  /** Paints the slider, the live number and the Run button from `initialCount`. Safe to call at any time. */
  function renderInitialCount() {
    const choice = initialCount;
    const slider = el("initialCountSlider");
    if (slider.value !== String(choice)) slider.value = String(choice);
    el("initialCountValue").textContent = String(choice);
    slider.setAttribute("aria-valuetext", incidentsText(choice));

    // The reports are written live by Gemini (ESI 1 to 5, no severity labels), so this tooltip says so.
    slider.title = `${incidentsText(choice)} generated live by Gemini with varied acuity levels (ESI 1 to 5) across Nairobi districts (range 1 to 30)`;

    // Run button: shows exactly what a click will send.
    el("runBtn").textContent = `Dispatch Agent (${choice})`;
  }

  /** The operator moved the slider: the number and the Run label follow immediately. */
  function chooseInitialCount(value) {
    const choice = normalizeChoice(value);
    if (choice === null) return;
    initialCount = choice;
    renderInitialCount();
  }

  /** After a NEW plan is created/opened by an operator action: expand the "Current Plan & Approval QR" accordion
   *  if it is collapsed (through its own toggle, so the height transition and map.invalidateSize() run as usual),
   *  then centre the card and focus it. Never called from background polling, so manual scrolling is not disturbed. */
  function revealPlanDrawer() {
    const planCard = document.querySelector(".plan-card.acc");
    if (!planCard) return;
    const wasOpen = planCard.classList.contains("is-open");
    if (!wasOpen) {
      const toggle = planCard.querySelector(":scope > h2 > .acc-toggle, :scope > .acc-toggle");
      if (toggle) toggle.click();
    }
    // a collapsed card needs its height transition to finish (SETTLE_MS = 340ms) so the centring uses the final height
    const delay = wasOpen ? 120 : 360;
    requestAnimationFrame(() => setTimeout(() => {
      if (!planCard.isConnected) return;
      if (!planCard.hasAttribute("tabindex")) planCard.setAttribute("tabindex", "-1");
      planCard.scrollIntoView({ behavior: "smooth", block: "center" });
      try { planCard.focus({ preventScroll: true }); } catch (_) { planCard.focus(); }
    }, delay));
  }

  function runAgent() {
    const choice = initialCount;                       // read now: the slider is locked while the request runs
    return guarded("Agent is triaging incidents and computing ETAs via OSRM… this may take a few seconds.", async () => {
      const result = await api(`/api/dispatch/run?count=${encodeURIComponent(choice)}`, { method: "POST" });
      await openPlan(result.plan_id);
      revealPlanDrawer();
      const warn = result.warnings.length ? ` — Critical warnings: ${result.warnings.length}` : "";
      setStatus(`Plan ${result.plan_id} (${result.summary.incidents} incidents): ${result.summary.dispatched} units proposed, ${result.summary.deferred} deferred${filteredNote(result.summary)}${warn}. Awaiting operator approval.`,
        result.warnings.length ? "warn" : "ok");
    });
  }

  /** "+10 Random Incidents": one batch of random Nairobi reports, triaged and planned like any other plan. */
  function sendRandom() {
    return guarded(`Agent is generating ${RANDOM_BATCH_SIZE} random Nairobi incidents, triaging them and computing ETAs… this may take a few seconds.`, async () => {
      const result = await api("/api/incidents/random", { method: "POST", body: { count: RANDOM_BATCH_SIZE } });
      await openPlan(result.plan_id);
      revealPlanDrawer();
      const warn = result.warnings.length ? ` — Critical warnings: ${result.warnings.length}` : "";
      const pre = result.preemptions.length ? ` — ${result.preemptions.length} unit(s) preempted from lower-acuity incidents` : "";
      setStatus(`Added ${result.summary.incidents} random incidents — Plan ${result.plan_id}: ${result.summary.dispatched} units proposed, ${result.summary.deferred} deferred${filteredNote(result.summary)}${pre}${warn}. Awaiting operator approval.`,
        result.warnings.length ? "warn" : "ok");
    });
  }

  function sendUrgent() {
    const text = el("urgentText").value.trim();
    // Empty text = ONE random incident (the server generates it). Typed text keeps the old behaviour.
    // A typed report goes to the clicked spot (default centre when nothing was picked); a random one gets
    // lat/lon ONLY when the user explicitly picked a pin, otherwise the server uses the generated neighbourhood.
    const picked = state.urgentPoint;
    const body = { raw_text: text };
    if (text) {
      const point = picked || DEFAULT_URGENT_POINT;
      body.lat = point.lat;
      body.lon = point.lng;
    } else if (picked) {
      body.lat = picked.lat;
      body.lon = picked.lng;
    }
    setPicking(false);                 // no further click may move the location while this is sent
    return guarded(text ? "Agent is triaging the surge incident and locating the nearest unit…" : "Generating and triaging one random incident…", async () => {
      const result = await api("/api/incidents/urgent", { method: "POST", body });
      await openPlan(result.plan_id);
      revealPlanDrawer();
      el("urgentText").value = "";
      clearUrgentPoint();            // the incident is now a real pin from /api/state
      const preempted = result.preemptions.length
        ? ` Unit ${result.assignments[0] ? result.assignments[0].unit_code : ""} will be preempted from a lower-acuity incident.` : "";
      const where = !text && result.generated && result.generated.area ? ` (random incident: ${result.generated.area})` : "";
      setStatus(`Plan ${result.plan_id} ready for approval.${where}${preempted}`, "ok");
    });
  }

  async function adminHeaders() {
    return state.adminKey ? { "X-Admin-Key": state.adminKey } : {};
  }

  function resetSimulation() {
    if (!confirm("This will delete all plans and the audit log and restore all units and beds to their initial state. Are you sure?")) return;
    return guarded("Resetting…", async () => {
      const doReset = async () => api("/api/reset", { method: "POST", headers: await adminHeaders() });
      let result;
      try {
        result = await doReset();
      } catch (error) {
        if (error.status !== 401) throw error;
        state.adminKey = prompt("The server requires the admin key (ADMIN_KEY):");
        if (!state.adminKey) throw error;
        result = await doReset();
      }
      initialCount = COUNT_DEFAULT;          // a reset puts the slider back to 1 (nothing is saved anywhere)
      renderInitialCount();
      stopPolling();
      stopAllAnimations();
      state.plan = null;
      testLayer.clearLayers();
      renderPlanCard(null);
      await syncSimSpeed();                  // the server keeps its speed over a reset; say it again anyway
      await refreshState();                  // the database is empty again, so the map empties too
      setStatus("Reset complete: all units available and ICU beds restored. Select the number of incidents, then press “Dispatch Agent”.", "ok");
    });
  }

  function testRoute() {
    const unit = state.ambulances[0];
    const hospital = state.hospitals[0];
    if (!unit || !hospital) { setStatus("Unit data not loaded yet.", "warn"); return; }
    return guarded(`Computing route ${unit.unit_code} to ${hospital.name} via OSRM…`, async () => {
      const query = new URLSearchParams({ amb_lat: unit.lat, amb_lon: unit.lon, hosp_lat: hospital.lat, hosp_lon: hospital.lon });
      const result = await api(`/api/test-route?${query}`);
      testLayer.clearLayers();
      L.polyline(result.geometry, { color: "#22d3ee", weight: 5 }).addTo(testLayer);   // no camera move
      setStatus(`${unit.unit_code} ← ${hospital.name}: ${result.eta_minutes} min, ${result.point_count} points, server: ${result.osrm_server}`, "ok");
    });
  }

  // ------------------------------------------------------------------ report

  function metricBox(value, label) {
    return `<div class="stat-box"><div class="num">${esc(value ?? "—")}</div><div class="lbl">${esc(label)}</div></div>`;
  }

  async function openReport() {
    const section = el("report");
    section.hidden = false;
    el("reportMeta").textContent = "Fetching report…";
    section.scrollIntoView({ behavior: "smooth", block: "start" });
    let report;
    try {
      report = await api("/api/report");
    } catch (error) {
      el("reportMeta").textContent = error.message;
      return;
    }

    try {
      const m = report.summary_metrics;
      // deferred_cases holds only genuine DEFERRED medical cases; filtered_calls (status FILTERED) is a separate list.
      const filteredCases = report.filtered_calls || [];
      const caseBox = d => `<div class="sub-box">${esiTag(d.esi_level)}
            <div class="text">${esc(d.raw_text)}</div><strong>Reason:</strong> <span class="text">${esc(d.deferral_reason)}</span></div>`;
      const filteredBox = d => `<div class="sub-box">${noneTag()}
            <div class="text">${esc(d.raw_text)}</div><strong>Rejection reason:</strong> <span class="text">${esc(d.filter_reason || "")}</span></div>`;
      el("reportMeta").textContent = `Generated: ${localTime(String(report.generated_at).replace("T", " ").replace(/\+.*$/, ""))}`;

      el("reportMetrics").innerHTML = [
        metricBox(m.total_incidents, "Total Incidents"),
        metricBox(m.total_assigned, "Dispatched Incidents"),
        metricBox(m.total_deferred, "Deferred Incidents"),
        ...(m.total_filtered ? [metricBox(m.total_filtered, "NONE — Rejected (Hoax / Non-Medical)")] : []),
        metricBox(m.total_preemptions, "Unit Preemptions"),
        metricBox(m.average_eta_minutes === null ? "—" : `${m.average_eta_minutes} min`, `Average Unit Response (${m.eta_cases_counted} incidents)`),
        metricBox(`${m.ambulances_busy} / ${m.ambulances_busy + m.ambulances_available}`, "Units Busy / Total"),
        ...Object.entries(m.incidents_by_esi).map(([level, n]) => metricBox(n, `ESI ${level}`)),
      ].join("");

      el("reportHospitals").innerHTML = report.hospitals_status.map(h =>
        `<div class="sub-box"><strong>${esc(h.name)}</strong> (Level ${esc(h.level)}) — ${h.has_icu ? `ICU: ${esc(h.icu_beds_available)} beds available` : "No ICU"}</div>`).join("");

      el("reportDeferred").innerHTML =
        (report.deferred_cases.length ? report.deferred_cases.map(caseBox).join("") : '<div class="sub-box">No deferred incidents.</div>')
        + (filteredCases.length ? `<h3>Rejected Calls — Hoax / Non-Medical (${filteredCases.length})</h3>${filteredCases.map(filteredBox).join("")}` : "");

      el("reportAudit").innerHTML = report.audit_trail.length
        ? `<div class="audit-scroll"><table class="audit-table"><thead><tr><th>Time (UTC)</th><th>Action</th><th>Plan</th><th>Details</th></tr></thead><tbody>${
            report.audit_trail.map(a => {
              // A filtered call is shown with the white NONE badge (never an ESI badge) in its audit line.
              const filtered = a.action_type === "INCIDENT_FILTERED";
              const details = filtered ? esc(a.details).replace("NONE \u2014 Non-Medical", `${noneTag()} \u2014 Non-Medical`) : esc(a.details);
              return `<tr><td class="ltr">${esc(a.timestamp)}</td><td class="ltr">${filtered ? `${noneTag()} ` : ""}${esc(a.action_type)}</td>
              <td class="ltr">${esc(a.plan_id || "")}</td><td class="ltr">${details}</td></tr>`;
            }).join("")
          }</tbody></table></div>`
        : '<div class="sub-box">No records yet.</div>';
    } catch (error) {
      console.warn("Report rendering failed:", error);
      el("reportMeta").textContent = `Could not render part of the report: ${error.message}`;
    }
  }

  // ------------------------------------------------------------------ chat

  function addChat(text, kind) {
    const box = el("chatMessages");
    const node = document.createElement("div");
    node.className = `chat-msg ${kind}`;
    node.textContent = text;                 // textContent: model output is never interpreted as HTML
    box.appendChild(node);
    box.scrollTop = box.scrollHeight;
    return node;
  }

  async function askChat(question) {
    const text = question.trim();
    if (!text) return;
    addChat(text, "user");
    const pending = addChat("…", "bot wait");
    el("chatSend").disabled = true;
    try {
      const result = await api("/api/chat", {
        method: "POST",
        body: { message: text, plan_id: state.plan ? state.plan.plan_id : null },
        timeoutMs: 60000,
      });
      pending.className = "chat-msg bot";
      pending.textContent = result.reply;
    } catch (error) {
      pending.className = "chat-msg err";
      pending.textContent = error.message;   // the real reason, for example a missing Gemini key
    } finally {
      el("chatSend").disabled = false;
      el("chatMessages").scrollTop = el("chatMessages").scrollHeight;
    }
  }

  // ------------------------------------------------------------------ events

  el("runBtn").addEventListener("click", runAgent);

  // On-map emergency HUD interactions (bell drawer toggle, toast open/dismiss, mute toggle)
  const emgBtn = document.getElementById("mapEmergencyBtn");
  const emgClose = document.getElementById("mapEmergencyClose");
  const emgToastBody = document.getElementById("mapEmergencyToastBody");
  const emgToastClose = document.getElementById("mapEmergencyToastClose");
  const emgMuteBtn = document.getElementById("mapEmergencyMuteBtn");
  if (emgBtn) {
    emgBtn.addEventListener("click", () => {
      emgDrawerOpen = !emgDrawerOpen;
      syncEmergencyDrawer();
    });
  }
  if (emgClose) {
    emgClose.addEventListener("click", () => {
      emgDrawerOpen = false;
      syncEmergencyDrawer();
    });
  }
  if (emgToastBody) {
    emgToastBody.addEventListener("click", () => {
      emgDrawerOpen = true;
      syncEmergencyDrawer();
    });
  }
  if (emgToastClose) {
    emgToastClose.addEventListener("click", () => {
      hideEmergencyToast();
    });
  }
  if (emgMuteBtn) {
    emgMuteBtn.addEventListener("click", () => {
      emgMuted = !emgMuted;
      emgMuteBtn.setAttribute("aria-pressed", String(emgMuted));
      emgMuteBtn.textContent = emgMuted ? "🔕" : "🔔";
      if (!emgMuted) playSoftAlertChime(emgLastDanger);
    });
  }

  el("urgentBtn").addEventListener("click", sendUrgent);
  // Board: tabs filter the list, a click (or Enter / Space) on a row flies the map to the incident.
  el("boardTabs").addEventListener("click", e => {
    const tab = e.target.closest(".board-tab");
    if (!tab || !BOARD_TABS.includes(tab.dataset.filter)) return;
    state.boardFilter = tab.dataset.filter;
    renderBoard(true);                                  // a new tab starts at its top; live updates never do
  });
  el("boardList").addEventListener("click", e => {
    const row = e.target.closest(".board-row");
    if (row) focusIncident(Number(row.dataset.incidentId));
  });
  el("boardList").addEventListener("keydown", e => {
    if (e.key !== "Enter" && e.key !== " ") return;
    const row = e.target.closest(".board-row");
    if (!row) return;
    e.preventDefault();
    focusIncident(Number(row.dataset.incidentId));
  });
  el("randomBtn").addEventListener("click", sendRandom);
  // "input" fires on every step while dragging (and on keyboard arrows), so the number and the Run label never lag behind.
  el("initialCountSlider").addEventListener("input", event => chooseInitialCount(event.target.value));
  // Coming back with the browser's Back button can restore the page from its cache with the old slider position: start at 1 again.
  window.addEventListener("pageshow", event => { if (event.persisted) { initialCount = COUNT_DEFAULT; renderInitialCount(); } });
  el("urgentText").addEventListener("keydown", e => { if (e.key === "Enter" && el("urgentText").value.trim()) sendUrgent(); });
  el("resetBtn").addEventListener("click", resetSimulation);
  el("testRouteBtn").addEventListener("click", testRoute);
  el("reportBtn").addEventListener("click", openReport);
  el("closeReportBtn").addEventListener("click", () => { el("report").hidden = true; });
  el("printBtn").addEventListener("click", () => window.print());
  // Every button that opens the analytics page navigates in the SAME tab (no target="_blank", no window.open).
  document.querySelectorAll("[data-nav]").forEach(btn =>
    btn.addEventListener("click", () => { window.location.href = "/" + btn.dataset.nav; }));
  // Playback speed: 1x (real time) <-> 6x (demo). Works mid-trip; no unit jumps (see setSpeed).
  el("speedBtn").addEventListener("click", () => setSpeed(clock.speed === 1 ? 6 : 1));
  map.on("zoomend", applyMarkerLooks);       // the parking offset beside a hospital depends on the zoom level
  el("refreshBtn").addEventListener("click", () => guarded("Refreshing…", async () => {
    if (state.plan) await openPlan(state.plan.plan_id);
    else await refreshState();
    setStatus("Refreshed.", "ok");
  }));

  document.querySelectorAll(".chip").forEach(chip => chip.addEventListener("click", () => askChat(chip.dataset.q)));
  el("chatForm").addEventListener("submit", event => {
    event.preventDefault();
    const input = el("chatInput");
    const text = input.value;
    input.value = "";
    askChat(text);
  });

  // Choose where a sudden incident happens by clicking the map (optional).
  // One tick = one click: the box unticks itself after the click, so later clicks never move the point.
  function setPicking(on) {
    el("pickLocation").checked = on;         // setting it here does not fire "change"
    el("map").classList.toggle("picking", on);
  }

  function clearUrgentPoint() {
    state.urgentPoint = null;
    if (urgentMarker) { map.removeLayer(urgentMarker); urgentMarker = null; }
  }

  el("pickLocation").addEventListener("change", event => {
    setPicking(event.target.checked);
    if (event.target.checked) {
      setStatus("Click once on the map to set the surge incident location.");
    } else {                                 // the operator cancelled: back to the default location
      clearUrgentPoint();
      setStatus("Location selection cancelled: the default location will be used.");
    }
  });

  map.on("click", event => {
    if (!el("pickLocation").checked) return;
    const { lat, lng } = event.latlng;       // the exact clicked spot, never rounded
    state.urgentPoint = { lat, lng };
    if (urgentMarker) urgentMarker.setLatLng([lat, lng]);
    else {
      urgentMarker = L.marker([lat, lng], {
        icon: divIcon('<div class="target-pin"></div>', 34),   // centred on the point
        interactive: false,                  // never swallows a later map click
        keyboard: false,
        zIndexOffset: 2000,                  // above every badge
      }).addTo(map);
    }
    setPicking(false);
    setStatus(`Surge incident location set: ${lat.toFixed(5)}, ${lng.toFixed(5)}`, "ok");
  });

  renderLegendIcons();
  renderSpeedButton();
  renderInitialCount();
  addChat("I answer your questions from live system data (plan, units, hospitals) via Gemini.", "bot");

  // ------------------------------------------------------------------ start

  (async function init() {
    renderPlanCard(null);
    await syncSimSpeed();                    // the speed kept from the last visit (localStorage) paces the server's drives home
    try {
      await refreshState();                  // every earlier incident and route shows even without a plan
      let planId = params.get("plan_id");
      if (!planId) {
        const list = await api("/api/plans");
        planId = list.plans.length ? list.plans[0].plan_id : null;   // newest plan
      }
      if (planId) await openPlan(planId);
      setStatus(`Loaded: ${state.ambulances.length} ambulance units and ${state.hospitals.length} health facilities.`, "ok");
    } catch (error) {
      setStatus(error.message, "err");
    }
  })();
})();
