/* analytics.js: the dedicated Time-Series Analytics page (analytics.html).

   Fetches live data from the backend and hands it to VKReportChart (js/report-chart.js), which draws the charts
   AND the "Manual vs. Smart Dispatch" card for judges (audit-log size and deferral reasons come from /api/report):
     1. GET /api/analytics/time-series   light endpoint (only the chart data)
     2. GET /api/report                  fallback when the server is an older build without the endpoint
   It refreshes every 10 seconds (switch in the header) and always tells the user what it is doing.
   A plain script: it does not depend on common.js, so it works even if that file is stale. */

(() => {
  "use strict";

  const $ = id => document.getElementById(id);
  const params = new URLSearchParams(location.search);
  const API = (params.get("api") || (location.protocol.startsWith("http") ? "" : "http://127.0.0.1:8000")).replace(/\/+$/, "");
  const REFRESH_MS = 10000;

  let timer = null;
  let busy = false;
  let firstLoad = true;

  async function getJson(path) {
    const controller = new AbortController();
    const stop = setTimeout(() => controller.abort(), 20000);
    try {
      const response = await fetch(API + path, { cache: "no-store", signal: controller.signal });
      let data = null;
      try { data = await response.json(); } catch (_) { /* not JSON */ }
      if (!response.ok) {
        const detail = data && data.detail;
        const error = new Error(typeof detail === "string" ? detail : `HTTP ${response.status}`);
        error.status = response.status;
        throw error;
      }
      return data;
    } catch (error) {
      if (error.name === "AbortError") throw new Error("The request timed out.");
      if (error instanceof TypeError) throw new Error("Unable to reach the server. Make sure it is running.");
      throw error;
    } finally {
      clearTimeout(stop);
    }
  }

  /** -> { time_series, time_series_error, generated_at } from the light endpoint, or from the full report. */
  async function load() {
    try {
      return await getJson("/api/analytics/time-series");
    } catch (error) {
      if (error.status !== 404 && error.status !== 405) throw error;      // only an old server falls back
      const report = await getJson("/api/report");
      return { time_series: report.time_series, time_series_error: report.time_series_error, generated_at: report.generated_at };
    }
  }

  /** Audit trail + deferral reasons for the "Manual vs. Smart Dispatch" card. Best effort: a failure only leaves
      those two facts as "not loaded", it never blocks the charts. */
  async function loadExtras() {
    try {
      const report = await getJson("/api/report");
      return {
        audit_trail: Array.isArray(report.audit_trail) ? report.audit_trail : null,
        deferred_cases: Array.isArray(report.deferred_cases) ? report.deferred_cases : null,
      };
    } catch (_) {
      return null;
    }
  }

  function stamp(text) { $("anStatus").textContent = text; }

  async function refresh() {
    if (busy) return;
    busy = true;
    $("anRefreshBtn").disabled = true;
    if (firstLoad) VKReportChart.status("loading");
    try {
      const [data, extras] = await Promise.all([load(), loadExtras()]);
      VKReportChart.render(data.time_series, data.time_series_error, extras);
      const ts = data.time_series;
      const points = ts && Array.isArray(ts.points) ? ts.points.length : 0;
      const total = ts && ts.summary ? ts.summary.total_incidents : 0;
      const when = new Date().toLocaleTimeString("en-GB");
      stamp(points
        ? `Last updated ${when} — ${total} incident${total === 1 ? "" : "s"} across ${points} time point${points === 1 ? "" : "s"}.`
        : `Last updated ${when} — no time points to plot${data.time_series_error ? " (a server-side calculation error occurred)" : ""}.`);
    } catch (error) {
      VKReportChart.status("error", `Time-series analytics could not be loaded: ${error.message}`);
      stamp(`Refresh failed (${new Date().toLocaleTimeString("en-GB")}): ${error.message} — will retry automatically.`);
    } finally {
      firstLoad = false;
      busy = false;
      $("anRefreshBtn").disabled = false;
    }
  }

  function schedule() {
    clearInterval(timer);
    timer = $("anAuto").checked ? setInterval(() => { if (!document.hidden) refresh(); }, REFRESH_MS) : null;
  }

  $("anRefreshBtn").addEventListener("click", refresh);
  $("anAuto").addEventListener("change", schedule);
  $("anPrintBtn").addEventListener("click", () => window.print());
  // Back to the map in the SAME tab (no target="_blank", no window.open).
  const backBtn = $("anBackBtn");
  if (backBtn) backBtn.addEventListener("click", () => { window.location.href = "/"; });
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });

  refresh();
  schedule();
})();
