/* report-chart.js: the Time-Series Analytics chart and the "Manual vs. Smart Dispatch" card (dedicated analytics.html page only;
   the post-crisis report on index.html no longer loads this file).

   Plain script, plain inline SVG: no library, no CDN, no network request, so it works offline on the demo laptop.
   It only DRAWS what the backend sends as `time_series` (built by backend/analytics.py).

   Public API (all safe to call at any time, none of them throws):
     VKReportChart.status(kind, message)   kind = "loading" | "error" | "empty": shows a visible message box
     VKReportChart.render(ts, errorText, extras)   draws the chart; a null/empty ts shows a readable message instead.
                                           `extras` (optional) = the full /api/report object ({audit_trail, deferred_cases});
                                           it only feeds the "Manual vs. Smart Dispatch" card (#vkCompare), nothing else.

   Why the chart can no longer end up as a silent blank box:
     * every SVG element carries its own fill / stroke / font attributes, so a stale or missing stylesheet cannot
       turn the click-areas into a black slab or make lines and labels invisible;
     * the status box (#tsEmpty) is visible by default and is replaced only when real data is drawn;
     * the data table under the chart is built from the same numbers, so even if drawing the SVG ever fails the
       numbers are still on screen, together with a message that says what went wrong;
     * the data is normalised first, so a missing field or a string number cannot crash the drawing code.

   Two views, one toggle:
     volume : bars = incidents per time point, line = average ETA (minutes, right axis)
     esi    : stacked bars = ESI 1-5 mix per time point (counts, or 100% shares with the small switch)
*/

const VKReportChart = (() => {
  "use strict";

  const SVG_NS = "http://www.w3.org/2000/svg";
  const $ = id => document.getElementById(id);
  const esc = value => String(value ?? "").replace(/[&<>"']/g, ch => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));

  const W = 760, H = 320;
  const M = { left: 46, right: 50, top: 18, bottom: 58 };
  const PLOT_W = W - M.left - M.right;
  const PLOT_H = H - M.top - M.bottom;
  const ESI_NAMES = { 1: "Resuscitation", 2: "Emergent", 3: "Urgent", 4: "Less Urgent", 5: "Non-Urgent" };
  const LEVELS = [1, 2, 3, 4, 5];

  // Colours live HERE as well as in the stylesheet: the SVG must look right even if no CSS file reached the browser.
  const C = {
    text: "#f8fafc", muted: "#cbd5e1", grid: "rgba(148,163,184,0.35)", base: "rgba(203,213,225,0.7)",
    bar: "#38bdf8", eta: "#fb923c", etaDotStroke: "#0f172a", segStroke: "rgba(15,23,42,0.55)",
    hover: "rgba(148,163,184,0.20)",
    esi: { 1: "#dc2626", 2: "#ea580c", 3: "#ca8a04", 4: "#16a34a", 5: "#2563eb" },
  };
  const FONT = "system-ui, -apple-system, 'Segoe UI', Tahoma, sans-serif";

  const view = { data: null, tab: "volume", share: false, selected: null };

  // ------------------------------------------------------------ helpers

  const isNum = v => typeof v === "number" && isFinite(v);
  const num = (v, fallback = 0) => { const n = Number(v); return isFinite(n) ? n : fallback; };
  const pl = (n, one, many = one + "s") => `${n} ${num(n) === 1 ? one : many}`;   // "1 incident" / "3 incidents"
  const fmtMin = v => (isNum(v) ? `${v.toFixed(1)} min` : "—");
  const fmtPct = v => (isNum(v) ? `${v.toFixed(1)}%` : "—");
  const tick = (iso, withSeconds) => {
    const d = new Date(iso);
    if (isNaN(d)) return "?";
    return d.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", ...(withSeconds ? { second: "2-digit" } : {}) });
  };
  const dayOf = iso => { const d = new Date(iso); return isNaN(d) ? "" : d.toLocaleDateString("en-GB", { day: "2-digit", month: "2-digit" }); };

  /** A round axis maximum and its ticks (at most ~5), always whole numbers for counts. */
  function niceScale(max, integer) {
    const top = Math.max(max, integer ? 1 : 0.1);
    const rough = top / 4;
    const pow = Math.pow(10, Math.floor(Math.log10(rough)));
    let step = [1, 2, 5, 10].map(m => m * pow).find(s => s >= rough) || pow * 10;
    if (integer) step = Math.max(1, Math.round(step));
    const ticks = [];
    for (let v = 0; v <= top + step * 0.999; v += step) { ticks.push(Math.round(v * 100) / 100); if (ticks.length > 8) break; }
    return { max: ticks[ticks.length - 1], ticks };
  }

  function node(name, attrs = {}, text) {
    const n = document.createElementNS(SVG_NS, name);
    for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, String(v));
    if (text !== undefined) n.textContent = text;
    return n;
  }

  /** <text> with its colour and size set as attributes (works without any stylesheet). */
  function label(x, y, text, { anchor = "middle", fill = C.muted, size = 11, weight = "400", cls = "", opacity } = {}) {
    return node("text", {
      x, y, "text-anchor": anchor, fill, "font-size": size, "font-weight": weight, "font-family": FONT,
      ...(cls ? { class: cls } : {}), ...(opacity !== undefined ? { opacity } : {}),
    }, text);
  }

  /** Turns whatever arrived into the shape the drawing code expects. Returns null when there is nothing to draw. */
  function normalise(ts) {
    if (!ts || typeof ts !== "object" || !Array.isArray(ts.points) || ts.points.length === 0) return null;
    const points = ts.points.map((p, i) => {
      const src = (p && typeof p === "object") ? p : {};
      const esiSrc = (src.esi && typeof src.esi === "object") ? src.esi : {};
      const esi = {};
      LEVELS.forEach(l => { esi[l] = Math.max(0, num(esiSrc[l] ?? esiSrc[String(l)])); });
      const eta = src.eta_avg === null || src.eta_avg === undefined ? null : num(src.eta_avg, null);
      return {
        index: num(src.index, i + 1), start: src.start ?? null, end: src.end ?? null,
        incidents: Math.max(0, num(src.incidents)), esi, unclassified: num(src.unclassified),
        assigned: num(src.assigned), deferred: num(src.deferred), plans: num(src.plans),
        eta_avg: eta, eta_max: src.eta_max === null || src.eta_max === undefined ? null : num(src.eta_max, null),
        eta_n: num(src.eta_n),
      };
    });
    return { ...ts, mode: ts.mode === "time" ? "time" : "batch", points, summary: (ts.summary && typeof ts.summary === "object") ? ts.summary : {} };
  }

  function axisLabel(ts, p, multiDay) {
    if (ts.mode === "time") return [tick(p.start), multiDay ? dayOf(p.start) : ""];
    return [`#${p.index}`, tick(p.start, true)];
  }

  function detailText(ts, p) {
    const head = ts.mode === "time"
      ? `${dayOf(p.start)} ${tick(p.start)}`
      : `Batch ${p.index} · ${tick(p.start, true)}`;
    const esi = LEVELS.map(l => `ESI ${l}: ${p.esi[l]}`).join(" · ");
    const extra = p.unclassified ? ` · Unclassified: ${p.unclassified}` : "";
    return `${head} — ${pl(p.incidents, "incident")} (${esi}${extra}) — Average unit ETA: ${p.eta_avg === null ? "— (awaiting plan approval)" : `${fmtMin(p.eta_avg)} (${pl(p.eta_n, "case")})`}`
      + ` — Proposed plans: ${p.plans} — Dispatched: ${p.assigned} · Deferred: ${p.deferred}`;
  }

  // ------------------------------------------------------------ drawing

  function drawFrame(svg, scaleL, scaleR, leftTitle, rightTitle) {
    for (const t of scaleL.ticks) {
      const y = M.top + PLOT_H - (t / scaleL.max) * PLOT_H;
      svg.appendChild(node("line", { x1: M.left, x2: W - M.right, y1: y, y2: y, stroke: C.grid, "stroke-width": 1, "stroke-dasharray": "3 4", class: "ts-grid" }));
      svg.appendChild(label(M.left - 7, y + 4, String(t), { anchor: "end", cls: "ts-tick" }));
    }
    if (scaleR) {
      for (const t of scaleR.ticks) {
        const y = M.top + PLOT_H - (t / scaleR.max) * PLOT_H;
        svg.appendChild(label(W - M.right + 7, y + 4, String(t), { anchor: "start", fill: "#fdba74", cls: "ts-tick ts-tick-eta" }));
      }
    }
    svg.appendChild(label(M.left, 11, leftTitle, { anchor: "start", size: 10.5, weight: "700", cls: "ts-axis-title" }));
    if (rightTitle) svg.appendChild(label(W - M.right, 11, rightTitle, { anchor: "end", size: 10.5, weight: "700", fill: "#fdba74", cls: "ts-axis-title ts-tick-eta" }));
    svg.appendChild(node("line", { x1: M.left, x2: W - M.right, y1: M.top + PLOT_H, y2: M.top + PLOT_H, stroke: C.base, "stroke-width": 1, class: "ts-baseline" }));
  }

  function drawXLabels(svg, ts, bandW) {
    const pts = ts.points;
    const stride = Math.max(1, Math.ceil(pts.length / 12));
    const multiDay = ts.mode === "time" && dayOf(pts[0].start) !== dayOf(pts[pts.length - 1].start);
    pts.forEach((p, i) => {
      if (i % stride !== 0 && i !== pts.length - 1) return;
      const cx = M.left + bandW * (i + 0.5);
      const [a, b] = axisLabel(ts, p, multiDay);
      svg.appendChild(label(cx, M.top + PLOT_H + 17, a, { cls: "ts-xlabel" }));
      if (b) svg.appendChild(label(cx, M.top + PLOT_H + 31, b, { size: 10, opacity: 0.8, cls: "ts-xlabel ts-xlabel-2" }));
    });
  }

  /** Invisible click/hover areas on top. fill="transparent" is an attribute, so they stay see-through without CSS. */
  function drawHitAreas(svg, ts, bandW) {
    ts.points.forEach((p, i) => {
      const hit = node("rect", {
        x: M.left + bandW * i, y: M.top, width: bandW, height: PLOT_H, fill: "transparent", "fill-opacity": 0, class: "ts-hit",
        tabindex: "0", role: "button", "aria-label": detailText(ts, p), "data-i": i, style: "cursor:pointer;outline:none",
      });
      hit.appendChild(node("title", {}, detailText(ts, p)));
      const pick = () => select(i);
      hit.addEventListener("mouseenter", pick);
      hit.addEventListener("focus", pick);
      hit.addEventListener("click", pick);
      svg.appendChild(hit);
    });
  }

  /** The highlight behind the selected point; drawn first so it sits under the bars. */
  function drawHighlight(svg, bandW) {
    svg.appendChild(node("rect", { id: "tsHighlight", x: 0, y: M.top, width: bandW, height: PLOT_H, fill: C.hover, opacity: 0, rx: 4 }));
  }

  function drawVolume(svg, ts) {
    const pts = ts.points;
    const bandW = PLOT_W / pts.length;
    const barW = Math.min(56, bandW * 0.62);
    const scaleL = niceScale(Math.max(...pts.map(p => p.incidents)), true);
    const maxEta = Math.max(0, ...pts.map(p => p.eta_avg ?? 0));
    const scaleR = maxEta > 0 ? niceScale(maxEta, false) : null;
    drawFrame(svg, scaleL, scaleR, "Incident count", scaleR ? "Average ETA (min)" : "");
    drawHighlight(svg, bandW);

    pts.forEach((p, i) => {
      const cx = M.left + bandW * (i + 0.5);
      const h = (p.incidents / scaleL.max) * PLOT_H;
      svg.appendChild(node("rect", { x: cx - barW / 2, y: M.top + PLOT_H - h, width: barW, height: Math.max(h, p.incidents ? 1 : 0), rx: 3, fill: C.bar, "fill-opacity": 0.9, class: "ts-bar", "data-i": i }));
      if (pts.length <= 14) svg.appendChild(label(cx, M.top + PLOT_H - h - 5, String(p.incidents), { fill: C.text, weight: "700", cls: "ts-value" }));
    });

    if (scaleR) {
      // The ETA line is broken wherever a point has no ETA yet (plan not approved), never drawn through zero.
      let path = "", pen = false;
      const dots = [];
      pts.forEach((p, i) => {
        if (p.eta_avg === null) { pen = false; return; }
        const x = M.left + bandW * (i + 0.5);
        const y = M.top + PLOT_H - (p.eta_avg / scaleR.max) * PLOT_H;
        path += `${pen ? "L" : "M"}${x.toFixed(1)} ${y.toFixed(1)} `;
        pen = true;
        dots.push([x, y, i]);
      });
      if (path) svg.appendChild(node("path", { d: path.trim(), fill: "none", stroke: C.eta, "stroke-width": 2.5, "stroke-linejoin": "round", "stroke-linecap": "round", class: "ts-eta-line" }));
      dots.forEach(([x, y, i]) => svg.appendChild(node("circle", { cx: x, cy: y, r: 4.5, fill: C.eta, stroke: C.etaDotStroke, "stroke-width": 1.5, class: "ts-eta-dot", "data-i": i })));
    }
    drawXLabels(svg, ts, bandW);
    drawHitAreas(svg, ts, bandW);
  }

  function drawEsi(svg, ts) {
    const pts = ts.points;
    const bandW = PLOT_W / pts.length;
    const barW = Math.min(56, bandW * 0.62);
    const share = view.share;
    const scaleL = share ? { max: 100, ticks: [0, 25, 50, 75, 100] }
                         : niceScale(Math.max(...pts.map(p => p.incidents)), true);
    drawFrame(svg, scaleL, null, share ? "Share per ESI level (%)" : "Incident count", "");
    drawHighlight(svg, bandW);

    pts.forEach((p, i) => {
      const cx = M.left + bandW * (i + 0.5);
      const classified = LEVELS.reduce((s, l) => s + p.esi[l], 0);
      let yCursor = M.top + PLOT_H;
      LEVELS.forEach(level => {                                  // ESI 1 sits at the bottom
        const n = p.esi[level];
        if (!n) return;
        const value = share ? (n / classified) * 100 : n;
        const h = (value / scaleL.max) * PLOT_H;
        yCursor -= h;
        svg.appendChild(node("rect", { x: cx - barW / 2, y: yCursor, width: barW, height: h, fill: C.esi[level], stroke: C.segStroke, "stroke-width": 1, class: `ts-seg ts-seg-${level}`, "data-i": i }));
        if (h >= 14 && pts.length <= 14) {
          svg.appendChild(label(cx, yCursor + h / 2 + 4, share ? `${Math.round(value)}%` : String(n), { fill: "#fff", weight: "800", cls: "ts-seg-label" }));
        }
      });
      if (p.unclassified && !classified) {                       // a point with only unclassified incidents still shows a bar
        const h = (p.unclassified / scaleL.max) * PLOT_H;
        if (!share) svg.appendChild(node("rect", { x: cx - barW / 2, y: M.top + PLOT_H - h, width: barW, height: h, fill: "#64748b", "data-i": i }));
      }
    });
    drawXLabels(svg, ts, bandW);
    drawHitAreas(svg, ts, bandW);
  }

  // ------------------------------------------------------------ page wiring

  function select(i) {
    const ts = view.data;
    if (!ts || !ts.points[i]) return;
    view.selected = i;
    const detail = $("tsDetail");
    if (detail) detail.textContent = detailText(ts, ts.points[i]);
    const holder = $("tsChart");
    if (!holder) return;
    holder.querySelectorAll("[data-i]").forEach(n => {
      if (n.classList.contains("ts-hit")) return;
      n.setAttribute("opacity", n.getAttribute("data-i") === String(i) ? "1" : "0.55");
    });
    const hl = holder.querySelector("#tsHighlight");
    if (hl) {
      const bandW = PLOT_W / ts.points.length;
      hl.setAttribute("x", String(M.left + bandW * i));
      hl.setAttribute("opacity", "1");
    }
  }

  function legend() {
    const box = $("tsLegend");
    if (!box) return;
    const sw = (color, extra = "") => `<i class="ts-sw" style="display:inline-block;width:14px;height:14px;border-radius:3px;background:${color};${extra}"></i>`;
    const key = inner => `<span class="ts-key" style="display:inline-flex;align-items:center;gap:6px">${inner}</span>`;
    if (view.tab === "volume") {
      box.innerHTML = key(`${sw(C.bar)}Incidents (count)`) + key(`${sw(C.eta, "height:4px;border-radius:2px")}Average unit ETA (minutes)`);
    } else {
      box.innerHTML = LEVELS.map(l => key(`${sw(C.esi[l])}ESI ${l} · ${esc(ESI_NAMES[l])}`)).join("");
    }
  }

  function note(ts) {
    const box = $("tsNote");
    if (!box) return;
    const lines = [];
    if (ts.mode === "batch") lines.push(`Each point = one incident batch (incidents logged within ${num(ts.burst_gap_seconds, 10)} seconds).`);
    if (ts.mode === "time") lines.push(`Each point = a ${ts.bucket_minutes}-minute interval (empty intervals are hidden).`);
    if (ts.low_data) lines.push(`Limited data (${pl(ts.points.length, "time point")}): trends become clear after two or more batches.`);
    if (view.tab === "volume" && ts.points.every(p => p.eta_avg === null)) lines.push("No ETAs yet: they appear once a dispatch plan is approved.");
    if (ts.truncated_points) lines.push(`Showing the most recent ${pl(ts.points.length, "time point")} (${ts.truncated_points} older hidden).`);
    if (ts.undated_incidents) lines.push(`${pl(ts.undated_incidents, "incident")} without a timestamp not plotted.`);
    box.textContent = lines.join(" ");
  }

  function summaryBoxes(s) {
    const box = $("tsSummary");
    if (!box) return;
    const one = (value, text) => `<div class="stat-box"><div class="num">${esc(value ?? "—")}</div><div class="lbl">${esc(text)}</div></div>`;
    box.innerHTML = [
      one(fmtPct(s.critical_share_pct), `Critical-acuity share, ESI 1–2 (${s.critical_incidents ?? 0} of ${s.classified_incidents ?? 0})`),
      one(fmtMin(s.average_eta_minutes), `Average unit ETA (${pl(s.eta_cases_counted ?? 0, "case")})`),
      one(fmtMin(s.slowest_eta_minutes), "Slowest ETA"),
      one(fmtPct(s.deferral_rate_pct), "Deferred-incident rate"),
      one(s.plans_proposed ?? 0, "Proposed plans"),
    ].join("");
  }

  /** The same numbers as plain text: the fallback that is always readable, and what a screen reader gets. */
  function dataTable(ts) {
    const box = $("tsTable");
    if (!box) return;
    const head = ts.mode === "time" ? "Interval" : "Batch";
    const rows = ts.points.map(p => `<tr>
      <td>${esc(ts.mode === "time" ? `${dayOf(p.start)} ${tick(p.start)}` : `#${p.index} · ${tick(p.start, true)}`)}</td>
      <td>${p.incidents}</td>${LEVELS.map(l => `<td>${p.esi[l]}</td>`).join("")}
      <td>${p.eta_avg === null ? "—" : esc(fmtMin(p.eta_avg))}</td><td>${p.plans}</td><td>${p.assigned}</td><td>${p.deferred}</td></tr>`).join("");
    box.innerHTML = `<div style="overflow-x:auto"><table class="audit-table ts-table"><thead><tr>
      <th>${head}</th><th>Incidents</th>${LEVELS.map(l => `<th>ESI ${l}</th>`).join("")}<th>Average ETA</th><th>Plans</th><th>Dispatched</th><th>Deferred</th>
      </tr></thead><tbody>${rows}</tbody></table></div>`;
  }

  // ------------------------------------------------------------ Manual vs. Smart Dispatch (judges' card)

  /* Layout: a green live-summary banner on top, then TWO columns only:
       red   = Traditional Manual Dispatch   (qualitative description, never a number)
       green = Smart AI Dispatch - Vanguard Knights   (what the system does + this run's live figures, under a dashed divider)
     The project files (docs/data_sources, README, scenario) contain NO measured manual-dispatch figures, so none is
     invented anywhere: the red column only describes well-known operational limits of manual dispatch, in cautious
     wording ("may", "risk of ... increases"). Every number comes from this system's own data (time_series from the backend, plus
     audit_trail / deferred_cases of /api/report when available) and shows "—" or a "waiting" line when it is absent. */
  const CMP_ROWS = [
    { key: "triage", title: "Critical Triage Priority (ESI 1–2)",
      manual: "Calls are taken by phone or radio and acuity is estimated by a human, subjectively and under pressure; a critical patient may wait behind earlier, lower-acuity calls, and hospital ICU bed capacity is not automatically matched to the patient.",
      smart: "Every incident is explicitly assigned an ESI 1–5 acuity level, the critical ESI 1–2 share is displayed immediately, and critical cases are routed directly to hospitals with available ICU capacity only." },
    { key: "burst", title: "Handling Concurrent Incident Surges",
      manual: "The project sources contain no measured failure rates for manual dispatch during concurrent incidents, so no rate is quoted. Known operational reality: human cognitive overload when several calls arrive at once, fragmented tracking by voice or on paper, and delayed dispatch decisions.",
      smart: "Incidents are grouped into structured, time-tracked batches: batch size and acuity distribution, and what was dispatched versus deferred." },
    { key: "eta", title: "Unit ETA and Routing",
      manual: "Distance and route are estimated mentally, with map checks and phone calls made separately from the dispatch decision and repeated for each Nairobi hospital (e.g., Kenyatta, Mater, Nairobi West).",
      smart: "ETA is calculated from actual OSRM road routes and linked directly to the dispatch batch, with average and slowest ETA reported." },
    { key: "audit", title: "Deferral Handling and Auditability",
      manual: "Verbal or ad hoc deferrals with no record, and radio decisions that are hard to audit or justify afterwards.",
      smart: "Every deferred incident carries a written reason, and every step is time-stamped in a complete audit log." },
  ];

  const cut = (text, n) => { const t = String(text ?? "").replace(/\s+/g, " ").trim(); return t.length > n ? `${t.slice(0, n - 1)}…` : t; };
  const sumOf = (pts, key) => pts.reduce((a, p) => a + num(p[key]), 0);

  /** Dispatched / deferred totals, or null where they cannot be known exactly (older points were trimmed from the chart). */
  function dispatchCounts(ts, extras) {
    const pts = ts ? ts.points : [];
    const cases = extras && Array.isArray(extras.deferred_cases) ? extras.deferred_cases : null;
    const complete = !(ts && ts.truncated_points);
    return {
      assigned: complete ? sumOf(pts, "assigned") : null,
      deferred: cases ? cases.length : (complete ? sumOf(pts, "deferred") : null),
      cases,
    };
  }

  /** -> { waiting: bool, lines: [plain text] } for each criterion, from live numbers only. */
  function compareEvidence(ts, extras) {
    const out = {};
    const s = ts ? ts.summary : {};
    const pts = ts ? ts.points : [];
    const total = num(s.total_incidents, sumOf(pts, "incidents"));
    const noData = !ts || total === 0;
    const wait = text => ({ waiting: true, lines: [text] });

    // 1. triage
    if (noData) out.triage = wait("Awaiting data: generate incidents (1–30) to display live triage.");
    else {
      const classified = num(s.classified_incidents, 0);
      const lines = [`${classified} of ${pl(total, "incident")} triaged on the ESI 1–5 scale.`];
      if (classified > 0) {
        lines.push(`Critical-acuity share, ESI 1–2: ${fmtPct(s.critical_share_pct)} (${num(s.critical_incidents)} of ${classified}).`);
        if (!ts.truncated_points) lines.push(LEVELS.map(l => `ESI ${l}: ${sumOf(pts.map(p => ({ v: p.esi[l] })), "v")}`).join(" · "));
      } else lines.push("No triaged incidents yet.");
      const unc = sumOf(pts, "unclassified");
      if (unc) lines.push(`Unclassified: ${unc}.`);
      out.triage = { waiting: false, lines };
    }

    // 2. bursts
    if (noData) out.burst = wait("Awaiting data: generate an incident batch to display time tracking.");
    else {
      const n = pts.length;
      const unit = ts.mode === "time" ? `time interval${n === 1 ? "" : "s"} (${num(ts.bucket_minutes)} min each)` : `incident batch${n === 1 ? "" : "es"}`;
      const busiest = pts.reduce((a, p) => (p.incidents > a.incidents ? p : a), pts[0]);
      const last = pts[n - 1];
      const lines = [`${n} ${unit} tracked over time.`,
        `Largest: #${busiest.index} (${pl(busiest.incidents, "incident")}, of which critical ESI 1–2: ${busiest.esi[1] + busiest.esi[2]}).`];
      if (n > 1) lines.push(`Most recent: #${last.index} (${pl(last.incidents, "incident")} — dispatched ${last.assigned} · deferred ${last.deferred}).`);
      if (ts.low_data) lines.push("Limited data: batch comparison becomes meaningful after two or more batches.");
      out.burst = { waiting: false, lines };
    }

    // 3. ETA
    if (noData) out.eta = wait("Awaiting data: no ETAs yet.");
    else if (!isNum(s.average_eta_minutes)) out.eta = wait("Awaiting approval: ETAs appear once a dispatch plan is approved (QR approval).");
    else {
      const withEta = pts.filter(p => p.eta_avg !== null);
      const lines = [`Average ETA: ${fmtMin(s.average_eta_minutes)} · Slowest ETA: ${fmtMin(s.slowest_eta_minutes)} (${pl(num(s.eta_cases_counted), "case")}, OSRM routes).`,
        `Batches with an ETA: ${withEta.length} of ${pts.length}.`];
      const lastEta = withEta[withEta.length - 1];
      if (lastEta && withEta.length > 1) lines.push(`Latest batch with an ETA: #${lastEta.index} (average ${fmtMin(lastEta.eta_avg)}).`);
      out.eta = { waiting: false, lines };
    }

    // 4. deferrals + audit
    const auditN = extras && Array.isArray(extras.audit_trail) ? extras.audit_trail.length : null;
    if (noData && !auditN) {
      out.audit = wait("Awaiting data: no deferred incidents or audit entries yet.");
    } else {
      const { assigned, deferred, cases } = dispatchCounts(ts, extras);
      const lines = [];
      if (!noData) {
        const rate = isNum(s.deferral_rate_pct) ? ` (deferral rate ${fmtPct(s.deferral_rate_pct)})` : "";
        lines.push(`Dispatched: ${assigned ?? "—"} · Deferred: ${deferred ?? "—"}${rate}.`);
      }
      if (cases && cases.length) {
        const withReason = cases.filter(c => c && String(c.deferral_reason || "").trim());
        lines.push(`Written reasons: ${withReason.length} of ${cases.length}.`);
        withReason.slice(0, 2).forEach(c => lines.push(`Incident #${num(c.incident_id)}${c.esi_level ? ` (ESI ${num(c.esi_level)})` : ""}: ${cut(c.deferral_reason, 90)}`));
      } else if (cases && !cases.length && !noData) lines.push("No deferred incidents at present.");
      else if (!cases && deferred) lines.push("Deferral reasons are not loaded right now (available in the report).");
      lines.push(auditN !== null ? `Audit log: ${pl(auditN, "entry", "entries")} recorded.` : "Audit log: not loaded right now (available in the report).");
      out.audit = { waiting: false, lines };
    }
    return out;
  }

  /** The green banner: title + six live figures, or one plain sentence when there is nothing (or nothing reliable) to show. */
  function compareBanner(ts, extras, errorText) {
    const title = `<span class="vkc-banner-title">Live figures from this system:</span>`;
    const total = ts ? num(ts.summary.total_incidents, sumOf(ts.points, "incidents")) : 0;
    if (!ts || !total) {
      const msg = ts || !errorText
        ? "No live data yet: system figures appear here as soon as incidents are generated."
        : `Live figures could not be calculated (${errorText}). No substitute figures are shown; the qualitative description below remains valid.`;
      return `<div class="vkc-banner is-empty" role="status">${title}<span class="vkc-banner-msg">${esc(msg)}</span></div>`;
    }
    const s = ts.summary;
    const { assigned, deferred } = dispatchCounts(ts, extras);
    const audit = extras && Array.isArray(extras.audit_trail) ? extras.audit_trail.length : null;
    const items = [
      [total, "Total incidents"],
      [fmtPct(s.critical_share_pct), "Critical (ESI 1–2)"],
      [fmtMin(s.average_eta_minutes), "Average ETA"],
      [fmtMin(s.slowest_eta_minutes), "Slowest ETA"],
      [`${assigned ?? "—"} / ${deferred ?? "—"}`, "Dispatched / deferred"],
      [audit === null ? "—" : audit, "Audit entries"],
    ];
    return `<div class="vkc-banner" role="status">${title}<div class="vkc-stats">${
      items.map(([v, l]) => `<div class="vkc-stat"><div class="vkc-num">${esc(v)}</div><div class="vkc-lbl">${esc(l)}</div></div>`).join("")
    }</div></div>`;
  }

  /** Draws the judges' comparison card into #vkCompare (if the page has it). Never throws. */
  function renderCompare(ts, extras, errorText) {
    try {
      const box = $("vkCompare");
      if (!box) return;
      const ev = compareEvidence(ts, extras);
      const groups = CMP_ROWS.map(r => {
        const e = ev[r.key];
        return `<tbody class="vkc-group" data-state="${e.waiting ? "waiting" : "live"}">
          <tr class="vkc-band"><th scope="colgroup" colspan="2" class="vkc-crit">${esc(r.title)}</th></tr>
          <tr>
            <td class="vkc-manual" data-label="Traditional Manual Dispatch">${esc(r.manual)}</td>
            <td class="vkc-smart" data-label="Smart AI Dispatch — Vanguard Knights">
              <div class="vkc-cap">${esc(r.smart)}</div>
              <div class="vkc-live"><ul>${e.lines.map(l => `<li>${esc(l)}</li>`).join("")}</ul></div>
            </td>
          </tr>
        </tbody>`;
      }).join("");
      box.innerHTML = `
        <div class="vkc-head"><h3 id="vkCmpTitle">Traditional Manual Dispatch vs. Smart AI Dispatch (Vanguard Knights)</h3></div>
        ${compareBanner(ts, extras, errorText)}
        <div class="vkc-scroll"><table class="vkc-table" aria-labelledby="vkCmpTitle">
          <thead><tr><th scope="col" class="vkc-h-manual">Traditional Manual Dispatch</th>
            <th scope="col" class="vkc-h-smart">Smart AI Dispatch — <bdi>Vanguard Knights</bdi></th></tr></thead>
          ${groups}
        </table></div>
        <p class="vkc-foot muted"><strong>Documented project sources:</strong> Kenya hospital lists (Wikipedia), the Kenya Master Health Facility Registry (KMHFR), the SHA/KMPDC list of licensed facilities, data.afro.co.ke data (Makadara and Bahati hospitals), and OpenStreetMap maps via OSRM (see docs/data_sources). These sources cover health facilities and the road network only and contain no manual-dispatch performance figures for Nairobi; therefore the red column is qualitative and no assumed rate or number is shown. Local simulation: ETAs are estimates from OSRM road data, not from Google Maps or live traffic, and congestion is not modelled. ESI triage is an adaptation for simulation purposes and has not undergone clinical validation.</p>`;
    } catch (error) {
      console.warn("Manual-vs-smart card failed:", error);
    }
  }

  function setBlock(id, hidden) { const n = $(id); if (n) n.hidden = hidden; }

  /** Visible message in place of the chart. kind: "loading" | "error" | "empty". */
  function status(kind, message) {
    const box = $("tsEmpty");
    if (!box) return;
    const defaults = {
      loading: "Loading time-series analytics…",
      error: "Time-series analytics could not be loaded. The rest of the report is unaffected.",
      empty: "No time-series data yet: run the agent or add random incidents, then reopen the report.",
    };
    box.hidden = false;
    box.textContent = message || defaults[kind] || defaults.error;
    box.setAttribute("data-kind", kind);
    box.style.borderColor = kind === "error" ? "rgba(248,113,113,0.7)" : "";
    box.style.color = kind === "error" ? "#fecaca" : "";
    setBlock("tsBody", true);
    setBlock("tsTabs", true);
    view.data = null;
    const cmp = $("vkCompare");
    if (cmp && (kind !== "loading" || !cmp.firstChild)) renderCompare(null, null, kind === "error" ? message : "");
  }

  function draw() {
    const ts = view.data;
    const holder = $("tsChart");
    if (!holder) return;
    holder.textContent = "";
    const svg = node("svg", {
      viewBox: `0 0 ${W} ${H}`, class: "ts-svg", role: "img", preserveAspectRatio: "xMidYMid meet",
      width: "100%", style: "display:block;width:100%;height:auto;min-height:220px;max-height:420px",
      "aria-label": view.tab === "volume" ? "Chart of incident volume and average unit ETA over time" : "Chart of ESI 1–5 acuity-level distribution over time",
    });
    holder.appendChild(svg);
    if (view.tab === "volume") drawVolume(svg, ts); else drawEsi(svg, ts);
    legend();
    note(ts);
    const shareBtn = $("tsShareBtn");
    if (shareBtn) {
      shareBtn.hidden = view.tab !== "esi";
      shareBtn.setAttribute("aria-pressed", String(view.share));
      shareBtn.textContent = view.share ? "View: share %" : "View: count";
    }
    document.querySelectorAll(".ts-tab").forEach(b => {
      const on = b.dataset.tab === view.tab;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", String(on));
    });
    select(view.selected !== null && ts.points[view.selected] ? view.selected : ts.points.length - 1);   // newest point by default
  }

  /** Draws, and if drawing itself fails says so in the status box while keeping the data table visible. */
  function safeDraw() {
    try {
      draw();
    } catch (error) {
      console.warn("Time-series chart drawing failed:", error);
      const holder = $("tsChart");
      if (holder) holder.textContent = "";
      const box = $("tsEmpty");
      if (box) {
        box.hidden = false;
        box.textContent = `The chart could not be drawn (${error && error.message ? error.message : "unknown error"}). The figures are shown in the table below.`;
        box.setAttribute("data-kind", "error");
      }
      const wrap = $("tsTableWrap");
      if (wrap) wrap.open = true;
    }
  }

  let wired = false;
  function wire() {
    if (wired) return;
    wired = true;
    document.querySelectorAll(".ts-tab").forEach(b => b.addEventListener("click", () => {
      if (!view.data || b.dataset.tab === view.tab) return;
      view.tab = b.dataset.tab;
      safeDraw();
    }));
    const shareBtn = $("tsShareBtn");
    if (shareBtn) shareBtn.addEventListener("click", () => { view.share = !view.share; if (view.data) safeDraw(); });
  }

  /** Draws (or redraws) the section. Never throws. A null / empty ts shows a visible explanation instead. */
  function render(raw, errorText, extras) {
    try {
      if (!$("reportAnalytics")) return;                         // page without the analytics section
      wire();
      const ts = normalise(raw);
      renderCompare(ts, extras, errorText);
      if (!ts) {
        if (raw === null || raw === undefined) status("error", errorText ? `Time-series analytics could not be calculated: ${errorText}` : undefined);
        else status("empty");
        renderCompare(null, extras, raw === null || raw === undefined ? errorText : "");   // keep audit / deferral facts if we have them
        setBlock("tsTableWrap", true);
        return;
      }
      const box = $("tsEmpty");
      if (box) { box.hidden = true; box.removeAttribute("data-kind"); }
      setBlock("tsBody", false);
      setBlock("tsTabs", false);
      setBlock("tsTableWrap", false);
      view.data = ts;
      if (view.selected !== null && view.selected >= ts.points.length) view.selected = null;
      summaryBoxes(ts.summary);
      dataTable(ts);
      safeDraw();
    } catch (error) {
      console.warn("Time-series render failed:", error);
      status("error", `Time-series analytics could not be displayed (${error && error.message ? error.message : "unknown error"}).`);
    }
  }

  return { render, status };
})();
