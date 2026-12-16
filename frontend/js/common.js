/* Helpers shared by index.html and approval.html.
   A plain script (not an ES module) so it works on any Windows MIME setup. */

const VK = (() => {
  "use strict";

  const params = new URLSearchParams(location.search);

  // The pages are served by the FastAPI server itself, so the API is on the same origin.
  // ?api=http://host:8000 overrides it (for example when a page is opened from disk).
  const API = (params.get("api") || (location.protocol.startsWith("http") ? "" : "http://127.0.0.1:8000"))
    .replace(/\/+$/, "");

  const STATUS_LABEL = {
    WAITING_FOR_APPROVAL: "Pending Approval",
    APPROVED: "Approved",
    REJECTED: "Rejected",
  };

  // Emergency Severity Index (ESI) acuity names, shown as a tooltip on every ESI tag.
  const ESI_LABEL = {
    1: "Resuscitation",
    2: "Emergent",
    3: "Urgent",
    4: "Less urgent",
    5: "Non-urgent",
  };

  class ApiError extends Error {
    constructor(status, message) {
      super(message);
      this.status = status; // 0 = server unreachable
    }
  }

  // FastAPI sends "detail" as text, or as a list for 422 validation errors.
  function describe(detail) {
    if (!detail) return "";
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail)) return detail.map(d => d.msg || JSON.stringify(d)).join("; ");
    return JSON.stringify(detail);
  }

  /** Calls the backend and returns parsed JSON. Throws ApiError with the server's own message. */
  async function api(path, { method = "GET", body, headers = {}, timeoutMs = 120000 } = {}) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    let response;
    try {
      response = await fetch(API + path, {
        method,
        headers: { ...(body !== undefined ? { "Content-Type": "application/json" } : {}), ...headers },
        body: body !== undefined ? JSON.stringify(body) : undefined,
        signal: controller.signal,
      });
    } catch (error) {
      throw new ApiError(0, error.name === "AbortError"
        ? "Request timed out."
        : "Unable to reach the server. Confirm it is running and that you are on the same network.");
    } finally {
      clearTimeout(timer);
    }
    let data = null;
    try { data = await response.json(); } catch (_) { /* not JSON */ }
    if (!response.ok) throw new ApiError(response.status, describe(data && data.detail) || `HTTP ${response.status}`);
    return data;
  }

  /** Escapes text before it goes into innerHTML. Report text comes from callers, so never trust it. */
  function esc(value) {
    return String(value ?? "").replace(/[&<>"']/g, ch => (
      { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]
    ));
  }

  const el = id => document.getElementById(id);

  /** Minutes with one decimal, or a dash when unknown. */
  const minutes = value => (typeof value === "number" && isFinite(value) ? value.toFixed(1) : "—");

  function esiTag(level) {
    const n = Number(level);
    const valid = n >= 1 && n <= 5;
    const title = valid ? ` title="ESI ${n} — ${esc(ESI_LABEL[n])}"` : "";
    return `<span class="esi-tag esi-${valid ? n : 0}"${title}>ESI ${esc(level ?? "?")}</span>`;
  }

  function statusBadge(node, status) {
    node.textContent = STATUS_LABEL[status] || status;
    node.title = status;   // raw API status code stays available as a tooltip
    node.className = "badge" + (status === "APPROVED" ? " approved" : status === "REJECTED" ? " rejected" : "");
  }

  /** "2026-12-10 06:48:00" (UTC from SQLite) to a local 24-hour time string, e.g. "10 Dec 2026, 08:48:00". */
  function localTime(sqliteTimestamp) {
    if (!sqliteTimestamp) return "—";
    const date = new Date(String(sqliteTimestamp).replace(" ", "T") + "Z");
    return isNaN(date) ? String(sqliteTimestamp) : date.toLocaleString("en-GB", {
      year: "numeric", month: "short", day: "2-digit",
      hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
    });
  }

  /** Copies text. navigator.clipboard only exists on https/localhost, so fall back to execCommand. */
  async function copyText(text) {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
        return true;
      }
    } catch (_) { /* fall through */ }
    const box = document.createElement("textarea");
    box.value = text;
    box.setAttribute("readonly", "");
    box.style.position = "fixed";
    box.style.opacity = "0";
    document.body.appendChild(box);
    box.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch (_) { ok = false; }
    box.remove();
    return ok;
  }

  // ------------------------------------------------------------ alternative-plan note (.replan-note)
  // One collapsible component for approval.html and index.js (renderPlanCard). All visible strings live in
  // REPLAN_TEXT so a later UI translation only touches this object.
  const REPLAN_TEXT = {
    title: {
      standard: "Alternative plan after rejection",
      neutral_retriage: "Neutral re-triage",
      forced_medical_override: "Human override of prank filter",
    },
    // "0 changes" = the replan kept every assignment (including all critical ESI 1–2 assignments) as proposed.
    changeCount: n => `${n} ${n === 1 ? "change" : "changes"}`,
    expand: "Show alternative plan details",
  };

  /** Which kind of alternative plan this is: forced_medical_override > neutral_retriage > standard replan. */
  function replanKind(plan) {
    return plan.forced_medical_override ? "forced_medical_override" : plan.neutral_retriage ? "neutral_retriage" : "standard";
  }

  /** "INC-3: AMB-01 -> AMB-02 (unit and hospital changed)": the trailing "(... changed)" becomes a muted pill. */
  function replanChangeRow(change) {
    const text = String(change ?? "");
    const m = text.match(/^(.*?)\s*\(([^()]*\b(?:changed|unchanged|added|removed|dropped|new|deferred|dispatched|preempted)\b[^()]*)\)\s*$/i);
    if (!m) return `<li dir="ltr"><span class="replan-change-text">${esc(text)}</span></li>`;
    const tag = /unit/i.test(m[2]) && /hospital/i.test(m[2]) ? "both" : /hospital/i.test(m[2]) ? "hospital" : /unit/i.test(m[2]) ? "unit" : "other";
    return `<li dir="ltr"><span class="replan-change-text">${esc(m[1])}</span> <span class="replan-tag replan-tag-${tag}">${esc(m[2])}</span></li>`;
  }

  /**
   * Markup of the collapsed-by-default alternative-plan note.
   * opts.description: longer explanation shown inside the drawer; opts.open: start expanded (used only to keep a
   * drawer open across re-renders); opts.ids: add the legacy ids #replanText / #replanChanges (approval.html).
   */
  function replanNoteHtml(plan, opts = {}) {
    const kind = replanKind(plan);
    const hasChangeList = Array.isArray(plan.changes);   // an empty list still shows "0 changes"
    const changes = hasChangeList ? plan.changes : [];
    const open = !!opts.open;
    const panelId = `replanPanel-${String(plan.plan_id ?? "").replace(/[^\w-]/g, "")}`;
    const flow = `${plan.replaces_plan_id} → ${plan.plan_id}`;
    const title = REPLAN_TEXT.title[kind];
    return `<section class="replan-note${open ? " is-open" : ""}" data-kind="${kind}" data-plan-id="${esc(plan.plan_id)}">
      <button type="button" class="replan-toggle" aria-expanded="${open}" aria-controls="${esc(panelId)}" title="${esc(title)} · ${esc(flow)}">
        <svg class="replan-icon" viewBox="0 0 24 24" width="18" height="18" aria-hidden="true" focusable="false"><path d="M4 12a8 8 0 0 1 13.7-5.6L20 8.7M20 4v4.7h-4.7M20 12a8 8 0 0 1-13.7 5.6L4 15.3M4 20v-4.7h4.7" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>
        <span class="replan-head">
          <span class="replan-title">${esc(title)}</span>
          <bdi dir="ltr" class="replan-transition">${esc(flow)}</bdi>
        </span>
        ${hasChangeList ? `<span class="replan-count">${esc(REPLAN_TEXT.changeCount(changes.length))}</span>` : ""}
        <svg class="replan-chevron" viewBox="0 0 24 24" width="16" height="16" aria-hidden="true" focusable="false"><path d="M6 9l6 6 6-6" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/></svg>
      </button>
      <div class="replan-body" id="${esc(panelId)}" role="region" aria-label="${esc(REPLAN_TEXT.expand)}">
        <div class="replan-body-inner">
          ${opts.description ? `<p class="replan-desc"${opts.ids ? ' id="replanText"' : ""}>${esc(opts.description)}</p>` : ""}
          ${changes.length || opts.ids ? `<ul class="replan-changes"${opts.ids ? ' id="replanChanges"' : ""}>${changes.map(replanChangeRow).join("")}</ul>` : ""}
        </div>
      </div>
    </section>`;
  }

  /** Re-render helper: was the drawer for this plan open before innerHTML was replaced? */
  function replanWasOpen(container, planId) {
    const note = container && container.querySelector(".replan-note");
    return !!note && note.classList.contains("is-open") && note.dataset.planId === String(planId);
  }

  // One delegated handler for every .replan-toggle (the markup is rebuilt by innerHTML, so no per-node listeners).
  document.addEventListener("click", ev => {
    const btn = ev.target.closest && ev.target.closest(".replan-toggle");
    if (!btn) return;
    const note = btn.closest(".replan-note");
    const open = !note.classList.contains("is-open");
    note.classList.toggle("is-open", open);
    btn.setAttribute("aria-expanded", open ? "true" : "false");
  });

  const url = path => API + path;

  return { API, params, ApiError, api, url, esc, el, minutes, esiTag, statusBadge, localTime, copyText, STATUS_LABEL, ESI_LABEL, REPLAN_TEXT, replanNoteHtml, replanWasOpen };
})();
