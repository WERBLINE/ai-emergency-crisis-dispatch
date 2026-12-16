/* approval.html: shows the plan the AI proposed and sends the human decision.
   Everything shown comes from GET /api/plans/{id}. There is no built-in sample data:
   if the server cannot be reached, the page says so and shows nothing. */

(function () {
  "use strict";
  const { api, url, esc, el, minutes, esiTag, statusBadge, localTime, copyText, params, replanNoteHtml, replanWasOpen } = VK;

  const planId = params.get("plan_id");
  // newPlanId / rejectKind: what the reject answer said, so the alternative-plan link shows at once (before the reload).
  // rejectKind: "override" (prank filter overridden), "neutral" (neutral re-triage), "standard" or null.
  const state = { plan: null, pending: false, timer: null, newPlanId: null, rejectKind: null };

  const plural = (n, one, many) => (n === 1 ? one : many);

  function showBanner(message, kind) {
    const banner = el("banner");
    banner.textContent = message;
    banner.className = "banner " + kind;
    banner.hidden = false;
  }

  // ---------------------------------------------------------------- rendering

  function summaryBoxes(plan) {
    const s = plan.summary;
    const boxes = [
      [s.incidents, "Incidents"], [s.dispatched, "Units to dispatch"],
      [s.deferred, "Deferred"], [s.preempted, "Preempted"],
      [(plan.filtered_calls || []).length, "Rejected (prank)"],
    ];
    return boxes.map(([num, label]) =>
      `<div class="summary-box"><div class="num">${esc(num)}</div><div class="lbl">${label}</div></div>`).join("");
  }

  /** Every call of this plan was filtered as a prank: rejecting it is a HUMAN OVERRIDE of the AI filter. */
  function isOverrideCase(plan) {
    return !!plan && !plan.forced_medical_override && (plan.filtered_calls || []).length > 0 && plan.assignments.length === 0 && plan.deferrals.length === 0
      && !(plan.incidents || []).some(i => !i.is_prank_or_non_medical);
  }

  const noneTag = () => '<span class="none-tag" title="Non-medical call: no ESI level">NONE</span>';

  /** Rejecting THIS plan again revokes the earlier human override: a neutral, unbiased Gemini triage runs from scratch. */
  const isRevokeCase = plan => !!plan && !!plan.forced_medical_override;

  function assignmentCard(a, incident, preemption) {
    const inc = incident || {};
    const icu = inc.requires_icu ? '<span class="icu-tag">ICU</span>' : "";
    const note = preemption
      ? `<div class="note-preempt">⚠ This unit will be pulled from incident #<bdi>${esc(preemption.incident_id)}</bdi>` +
        (preemption.preempted_incident
          ? ` (ESI ${esc(preemption.preempted_incident.esi_level)}): <bdi>${esc(preemption.preempted_incident.raw_text)}</bdi>`
          : "") + ` — that incident will be deferred.</div>`
      : "";
    return `
      <article class="item${preemption ? " preempting" : ""}">
        <div class="item-top">
          <span><bdi>${esc(a.incident_ref)}</bdi> → <bdi>${esc(a.unit_code || a.ambulance_id)}</bdi></span>
          <span class="item-tags">${icu}${esiTag(inc.esi_level)}</span>
        </div>
        <div class="report-text">${esc(inc.raw_text || "")}</div>
        ${inc.clinical_summary ? `<div class="line"><strong>Clinical assessment:</strong> <span class="ltr">${esc(inc.clinical_summary)}</span></div>` : ""}
        <div class="line"><strong>Unit ETA to patient:</strong> <bdi>${minutes(a.eta_to_incident_min)}</bdi> min</div>
        <div class="line"><strong>Receiving hospital:</strong> <bdi>${esc(a.hospital_name || a.hospital_id)}</bdi>
          — <bdi>${minutes(a.eta_to_hospital_min)}</bdi> min from patient location</div>
        ${note}
      </article>`;
  }

  function deferralCard(d, incident) {
    const inc = incident || {};
    return `
      <article class="item">
        <div class="item-top"><span><bdi>${esc(d.incident_ref)}</bdi></span><span class="item-tags">${esiTag(inc.esi_level)}</span></div>
        <div class="report-text">${esc(inc.raw_text || "")}</div>
        <div class="line"><strong>Reason for deferral:</strong> <span class="ltr">${esc(d.reason)}</span></div>
      </article>`;
  }

  function filteredCard(f, incident) {
    const inc = incident || {};
    const id = f.incident_id ?? inc.incident_id;
    return `
      <article class="item filtered-item">
        <div class="item-top">
          <span><bdi>${esc(f.incident_ref)}</bdi>${id !== undefined && id !== null ? `<span class="item-id ltr">#${esc(id)}</span>` : ""}</span>
          <span class="item-tags">${noneTag()}</span>
        </div>
        <div class="report-text">${esc(inc.raw_text || "")}</div>
        <div class="line"><strong>Reason for rejection:</strong> <span class="ltr">${esc(f.reason || "")}</span></div>
      </article>`;
  }

  function render(plan) {
    state.plan = plan;
    statusBadge(el("statusBadge"), plan.status);
    el("planId").textContent = plan.plan_id;
    el("summary").innerHTML = summaryBoxes(plan);
    el("createdAt").textContent = `Created: ${localTime(plan.created_at)}` +
      (plan.decided_at ? ` — Decided: ${localTime(plan.decided_at)}` : "");

    const byRef = new Map(plan.incidents.map(i => [i.ref, i]));
    const rank = a => (byRef.get(a.incident_ref) || {}).esi_level ?? 9;

    el("warnings").innerHTML = plan.warnings.map(w => `<li class="ltr">${esc(w)}</li>`).join("");
    el("warningsCard").hidden = plan.warnings.length === 0;

    const preemptByUnit = new Map(plan.preemptions.map(p => [p.ambulance_id, p]));
    el("preemptCard").hidden = plan.preemptions.length === 0;
    el("preemptions").innerHTML = plan.preemptions.map(p => {
      const old = p.preempted_incident;
      return `<div class="item preempting"><div class="line">Unit <bdi>${esc(p.ambulance_id)}</bdi> is pulled from incident #<bdi>${esc(p.incident_id)}</bdi>` +
        (old ? ` (ESI ${esc(old.esi_level)}): <span class="ltr">${esc(old.raw_text)}</span>` : "") +
        `</div><div class="line"><strong>Reason:</strong> <span class="ltr">${esc(p.reason)}</span></div></div>`;
    }).join("");

    const assignments = [...plan.assignments].sort((a, b) => rank(a) - rank(b));
    el("assignments").innerHTML = assignments.length
      ? assignments.map(a => assignmentCard(a, byRef.get(a.incident_ref), preemptByUnit.get(a.ambulance_id))).join("")
      : '<p class="muted">No units proposed in this plan.</p>';

    const deferrals = [...plan.deferrals].sort((a, b) => ((byRef.get(a.incident_ref) || {}).esi_level ?? 9) - ((byRef.get(b.incident_ref) || {}).esi_level ?? 9));
    el("deferrals").innerHTML = deferrals.length
      ? deferrals.map(d => deferralCard(d, byRef.get(d.incident_ref))).join("")
      : '<p class="muted">No deferred incidents in this plan.</p>';

    const filtered = plan.filtered_calls || [];
    el("filteredCalls").innerHTML = filtered.length
      ? filtered.map(f => filteredCard(f, byRef.get(f.incident_ref))).join("")
      : '<p class="muted">No rejected calls in this plan.</p>';

    el("approvalUrl").textContent = plan.approval_url;
    const qr = url(`/api/plans/${encodeURIComponent(plan.plan_id)}/qr`);
    if (el("qrImage").getAttribute("src") !== qr) el("qrImage").src = qr;

    renderReplan(plan);
    updateDecisionControls();
    el("content").hidden = false;
  }

  /** A rejected plan links to its alternative; an alternative says what it replaces and what changed. */
  function renderReplan(plan) {
    const alt = el("altCard");
    // The id from the reject answer is used at once; the server's own link (audit log) takes over after the reload.
    const altId = plan.status === "REJECTED" ? (plan.alternative_plan_id || state.newPlanId) : null;
    alt.hidden = !altId;
    if (altId) {
      const kind = state.rejectKind || (isOverrideCase(plan) ? "override" : isRevokeCase(plan) ? "neutral" : "standard");
      el("altText").textContent = {
        override: `Plan rejected. Your rejection was treated as a human override of the prank filter: the call was re-triaged clinically (ESI 1–5) and an alternative plan (${altId}) was generated and is awaiting your decision.`,
        neutral: `Plan rejected and the human override revoked: Gemini re-triaged the call neutrally from scratch, and an alternative plan (${altId}) was generated and is awaiting your decision.`,
        standard: `Plan rejected. An alternative plan (${altId}) was generated automatically and is awaiting your decision.`,
      }[kind];
      el("altLink").href = `approval.html?plan_id=${encodeURIComponent(altId)}`;
    }
    const slot = el("replanCard");
    slot.hidden = !plan.replaces_plan_id;
    if (plan.replaces_plan_id) {
      const forced = plan.forced_medical_override || (plan.incidents || []).some(i => i.human_override);
      const description = forced
        ? `Human override: the previous plan (${plan.replaces_plan_id}) was rejected, so the calls filtered as prank were re-triaged clinically. This is an alternative plan. Rejecting it again revokes the override and triggers a neutral re-triage.`
        : plan.neutral_retriage
          ? `Neutral re-triage: the previous plan (${plan.replaces_plan_id}) was rejected, so Gemini re-triaged all calls from scratch with no prior guidance. This is an alternative plan.`
          : `The previous plan (${plan.replaces_plan_id}) was rejected. This is an alternative plan generated automatically.`;
      // Collapsed by default; a drawer the operator opened stays open across re-renders of the same plan.
      slot.innerHTML = replanNoteHtml({ ...plan, forced_medical_override: forced }, {
        description, ids: true, open: replanWasOpen(slot, plan.plan_id),
      });
    } else {
      slot.innerHTML = "";
    }
  }

  function updateDecisionControls() {
    const waiting = state.plan && state.plan.status === "WAITING_FOR_APPROVAL";
    el("approveBtn").disabled = !waiting || state.pending;
    el("rejectBtn").disabled = !waiting || state.pending;
    el("operatorNote").disabled = !waiting || state.pending;
    el("decisionHint").textContent = !waiting
      ? "A decision has been recorded for this plan and cannot be changed."
      : isOverrideCase(state.plan)
        ? "Every call in this plan was rejected as a prank. Rejecting the plan = human override of the AI filter: the call is re-triaged clinically (ESI 1–5) and an alternative dispatch plan is generated. Your note is sent to Gemini as context."
        : isRevokeCase(state.plan)
          ? "This plan resulted from a human override. Rejecting it = revoking the override: the call is re-triaged neutrally from scratch (Gemini). If it is a prank it returns as \"Rejected\" (NONE); otherwise an alternative plan with a different unit/hospital is generated."
          : "Approval dispatches the units and reserves ICU beds. Rejection changes nothing and automatically generates an alternative plan. If you enter a note before rejecting, severity is re-assessed neutrally (you may flag the call as a prank or adjust its acuity).";
  }

  // ---------------------------------------------------------------- loading

  async function load({ quiet = false } = {}) {
    if (!planId) {
      showBanner("This link contains no plan ID. Open this page from the QR code or from the map dashboard.", "err");
      el("statusBadge").textContent = "No plan";
      return;
    }
    try {
      render(await api(`/api/plans/${encodeURIComponent(planId)}`, { timeoutMs: 15000 }));
      if (!quiet) el("banner").hidden = true;
    } catch (error) {
      // Never fall back to made-up data: show the real problem instead.
      el("statusBadge").textContent = "Offline";
      el("statusBadge").className = "badge rejected";
      showBanner(error.status === 404
        ? `Plan ${planId} was not found on the server (the system may have been reset).`
        : error.message, "err");
      if (!state.plan) el("content").hidden = true;
    }
  }

  // While a plan waits, re-check it so a decision made on another device shows up here.
  function startAutoRefresh() {
    state.timer = setInterval(async () => {
      if (document.hidden || state.pending) return;
      if (state.plan && state.plan.status !== "WAITING_FOR_APPROVAL") { clearInterval(state.timer); return; }
      await load({ quiet: true });
    }, 5000);
  }

  // ---------------------------------------------------------------- decision

  async function decide(kind) {
    if (state.pending || !state.plan) return;
    const approve = kind === "approve";
    const count = state.plan.summary.dispatched;
    const override = !approve && isOverrideCase(state.plan);
    const revoke = !approve && isRevokeCase(state.plan);
    const hasNote = !!el("operatorNote").value.trim();
    const question = approve
      ? `${count} ambulance ${plural(count, "unit", "units")} will be dispatched now. Confirm approval?`
      : override
        ? "Every call in this plan was rejected as a prank. Rejecting the plan = human override of the AI filter: the call will be re-triaged clinically (ESI 1–5) and an alternative dispatch plan will be generated for your approval. No unit moves now. Confirm?"
        : revoke
          ? "This plan resulted from a human override. Rejecting it = revoking the override: Gemini will re-triage the call neutrally from scratch. If it is judged a prank it returns as \"Rejected\" (NONE); if it is judged medical, an alternative plan is generated. No unit moves now. Confirm?"
          : hasNote
            ? "Confirm rejection of this plan? No unit will move. Because you entered a note, Gemini will re-triage the calls neutrally (a call may be flagged as a prank or its acuity may change), then an alternative plan will be generated."
            : "Confirm rejection of this plan? No unit will move, and an alternative plan will be generated automatically.";
    if (!confirm(question)) return;

    state.pending = true;
    updateDecisionControls();
    try {
      const result = await api(`/api/plans/${encodeURIComponent(state.plan.plan_id)}/${kind}`, {
        method: "POST",
        body: { operator_note: el("operatorNote").value.trim() },
        timeoutMs: approve ? 30000 : 90000,     // a rejection also builds the alternative plan (routing calls)
      });
      if (approve) {
        const sent = result.dispatched.length, pulled = result.preempted.length, held = result.deferred.length;
        showBanner(`Plan approved: ${sent} ${plural(sent, "unit", "units")} dispatched` +
          (pulled ? `, ${pulled} ${plural(pulled, "unit", "units")} pulled from lower-acuity incidents` : "") +
          `, ${held} ${plural(held, "incident", "incidents")} deferred. Route lines are being drawn on the map.`, "ok");
      } else if (result.new_plan_id) {
        // Show the confirmation and the link to the alternative plan immediately; index.js picks the new plan up by itself.
        state.newPlanId = result.new_plan_id;
        state.rejectKind = result.human_override ? "override" : result.neutral_retriage ? "neutral" : "standard";
        const back = (result.filtered_incident_ids || []).length;
        showBanner(result.human_override
          ? `Plan rejected (human override of the prank filter). The call was re-triaged clinically and an alternative plan (${result.new_plan_id}) was generated: review and approve it using the button below.`
          : result.neutral_retriage
            ? `Plan rejected and override revoked. Gemini re-triaged the call neutrally: ` +
              (back ? `${back} ${plural(back, "call", "calls")} returned to "Rejected — Prank / Non-Medical" (NONE). ` : "it is still a medical call. ") +
              `An alternative plan (${result.new_plan_id}) is awaiting your decision: review it using the button below.`
            : `Plan rejected. No unit was changed. 🔄 An alternative plan (${result.new_plan_id}) was generated automatically: review and approve it using the button below.`, "ok");
        if (state.plan) renderReplan({ ...state.plan, status: "REJECTED" });
        el("altCard").scrollIntoView({ behavior: "smooth", block: "nearest" });
      } else {
        showBanner(result.replan_error
          ? `Plan rejected. No unit was changed, but the alternative plan could not be generated: ${result.replan_error}`
          : "Plan rejected. No unit was changed. There are no pending incidents that need an alternative plan.", result.replan_error ? "warn" : "ok");
      }
    } catch (error) {
      // 409 = already decided, or the situation changed since the plan was made. Nothing was changed.
      showBanner(`Decision not executed: ${error.message}`, "err");
    } finally {
      state.pending = false;
      await load({ quiet: true });   // always show the real state from the server
    }
  }

  // ---------------------------------------------------------------- start

  el("approveBtn").addEventListener("click", () => decide("approve"));
  el("rejectBtn").addEventListener("click", () => decide("reject"));
  el("copyBtn").addEventListener("click", async () => {
    const ok = await copyText(el("approvalUrl").textContent);
    showBanner(ok ? "Link copied." : "Automatic copy failed. Select the link and copy it manually.", ok ? "ok" : "warn");
  });

  load().then(() => { if (planId) startAutoRefresh(); });
})();
