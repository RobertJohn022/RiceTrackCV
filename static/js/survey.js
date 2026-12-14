// ========================================
// SURVEY SETTINGS
// ========================================
let surveySide = "left";

function surveyCal() {
  return state.surveyCal || {
    sec_per_meter: 3.0, sec_per_90deg: 2.0, capture_dwell_s: 3.0,
    max_captures: 30, max_distance_m: 50,
  };
}

function setSurveySide(side) {
  surveySide = side === "right" ? "right" : "left";
  [["left", "surveySideLeft"], ["right", "surveySideRight"]].forEach(([key, id]) => {
    const btn = document.getElementById(id);
    if (!btn) return;
    const on = key === surveySide;
    btn.classList.toggle("active", on);
    btn.setAttribute("aria-pressed", on ? "true" : "false");
  });
}

function readSurveyInputs() {
  const cal = surveyCal();
  const rawCap = parseInt(document.getElementById("surveyCaptures")?.value, 10);
  const rawDist = parseFloat(document.getElementById("surveyDistance")?.value);
  return {
    rawCap, rawDist,
    captures: Math.max(1, Math.min(cal.max_captures || 30, Number.isFinite(rawCap) ? rawCap : 1)),
    distance: Math.max(0.5, Math.min(cal.max_distance_m || 50, Number.isFinite(rawDist) ? rawDist : 0.5)),
  };
}

// ========================================
// DISTANCE AND TIME
// ========================================
function fmtMeters(v) {
  const n = Number(v) || 0;
  return Number.isInteger(n) ? String(n) : n.toFixed(1);
}

function fmtDuration(totalSeconds) {
  const s = Math.max(0, Math.round(Number(totalSeconds) || 0));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  const rem = s % 60;
  return rem ? `${m} min ${rem}s` : `${m} min`;
}

function computeSurveyEstimate(captures, distance) {
  const cal = surveyCal();
  const forward = captures * distance;
  const driveS = forward * cal.sec_per_meter;
  const turnS = (2 * captures + 2) * cal.sec_per_90deg;
  const captureS = captures * cal.capture_dwell_s;
  return { forward, totalDistance: forward * 2, totalS: driveS * 2 + turnS + captureS };
}

function refreshSurveyTotals() {
  const { captures, distance } = readSurveyInputs();
  const est = computeSurveyEstimate(captures, distance);
  const main = document.getElementById("surveyTotals");
  const sub = document.getElementById("surveyTotalsSub");
  if (main) {
    main.textContent = `${captures} capture${captures === 1 ? "" : "s"} × `
      + `${fmtMeters(distance)} m = ${fmtMeters(est.forward)} m total`;
  }
  if (sub) {
    sub.textContent = `about ${fmtDuration(est.totalS)} including turns, captures and the `
      + `${fmtMeters(est.forward)} m drive back to the start`;
  }
  renderSurveySteps(state.lastSurvey);
}

function applySecPerMeter(value) {
  state.surveyCal = Object.assign({}, surveyCal(), {
    sec_per_meter: Number(value) || 3.0,
  });
  refreshSurveyTotals();
}

// ========================================
// CURRENT AND NEXT STEP
// ========================================
function surveyStepPlan(s) {
  const total = Number(s.captures_total || 0);
  const index = Number(s.capture_index || 0);
  const side = s.side === "right" ? "right" : "left";
  const back = side === "right" ? "left" : "right";
  const dist = fmtMeters(s.distance_m);

  const text = {
    driving: `Driving ${dist} m to sampling point ${index} of ${total}`,
    turning_to_crop: `Turning 90° ${side} to face the crop`,
    capturing: `Capturing and evaluating sample ${index} of ${total}`,
    turning_back: `Turning 90° ${back} back onto the row`,
    turning_around: "Turning 180° to head back to the start",
    returning: `Driving ${fmtMeters(s.total_distance_m)} m back to the start`,
  };
  const follows = {
    driving: "turning_to_crop",
    turning_to_crop: "capturing",
    capturing: "turning_back",
    turning_back: index >= total ? "turning_around" : "driving",
    turning_around: "returning",
    returning: "done",
  };

  const now = text[s.phase];
  if (!now) return null;

  const nextPhase = follows[s.phase];
  let next;
  if (nextPhase === "done") {
    next = "Finish — survey complete";
  } else if (nextPhase === "driving") {
    next = `Driving ${dist} m to sampling point ${index + 1} of ${total}`;
  } else {
    next = text[nextPhase];
  }
  return { now, next };
}

function renderSurveySteps(s) {
  const nowEl = document.getElementById("surveyStepNow");
  const nextEl = document.getElementById("surveyStepNext");
  if (!nowEl || !nextEl) return;

  const plan = s && s.active ? surveyStepPlan(s) : null;
  if (plan) {
    nowEl.textContent = plan.now;
    nextEl.textContent = plan.next;
    return;
  }


  const { captures, distance } = readSurveyInputs();
  if (s && s.phase === "completed") nowEl.textContent = "Survey complete";
  else if (s && s.phase === "aborted") nowEl.textContent = "Survey stopped";
  else nowEl.textContent = "Not started";
  nextEl.textContent = `Driving ${fmtMeters(distance)} m to sampling point 1 of ${captures}`;
}

// ========================================
// START AND ABORT
// ========================================
function onSurveyActionClick() {
  if (state.surveyActive) abortSurvey();
  else startSurvey();
}

function showSurveyError(msg) {
  const box = document.getElementById("surveyError");
  if (!box) return;
  box.textContent = msg || "";
  box.style.display = msg ? "block" : "none";
}

async function startSurvey() {
  const cal = surveyCal();
  const maxCap = cal.max_captures || 30;
  const maxDist = cal.max_distance_m || 50;
  const { rawCap, rawDist } = readSurveyInputs();

  if (!Number.isFinite(rawCap) || rawCap < 1 || rawCap > maxCap) {
    showSurveyError(`Number of captures must be a whole number between 1 and ${maxCap}.`);
    return;
  }
  if (!Number.isFinite(rawDist) || rawDist < 0.5 || rawDist > maxDist) {
    showSurveyError(`Distance between captures must be between 0.5 and ${maxDist} m.`);
    return;
  }
  showSurveyError("");

  try {
    const res = await fetch("/api/auto_survey/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ captures: rawCap, distance_m: rawDist, side: surveySide })
    });
    const data = await res.json();
    if (!data.ok) showSurveyError(data.error || "Could not start the survey.");
  } catch (err) {
    showSurveyError("Could not reach the rover to start the survey.");
  }
  pollTelemetry();
}

async function abortSurvey() {
  try {
    await fetch("/api/auto_survey/stop", { method: "POST" });
    announceStatus("Survey aborted. All movement stopped.");
  } catch (err) {
    showSurveyError("Could not reach the rover to abort the survey.");
  }
  pollTelemetry();
}

// ========================================
// LIVE STATUS
// ========================================
const SURVEY_PHASE_TEXT = {
  driving: "Driving to the next sampling point",
  turning_to_crop: "Turning to face the crop",
  capturing: "Capturing and evaluating",
  turning_back: "Turning back onto the row",
  turning_around: "Turning around",
  returning: "Returning to the start",
};

function surveyPadHint(phase, side) {
  const crop = side === "right" ? "right" : "left";
  const away = crop === "right" ? "left" : "right";
  if (phase === "driving" || phase === "returning") return "forward";
  if (phase === "turning_to_crop" || phase === "turning_around") return crop;
  if (phase === "turning_back") return away;
  return "stop";
}

function applySurveyStatus(s) {
  const box = document.getElementById("surveyLiveBox");
  const chip = document.getElementById("surveyStatusChip");
  const actionBtn = document.getElementById("surveyActionBtn");
  const phaseTxt = document.getElementById("surveyPhaseText");
  const tag = document.getElementById("surveyCaptureTag");
  const fill = document.getElementById("surveyProgressFill");
  const timer = document.getElementById("surveyTimerText");
  const distTxt = document.getElementById("surveyDistText");
  const banner = document.getElementById("statusBanner");
  const bannerText = document.getElementById("statusBannerText");
  if (!box || !chip) return;

  const active = !!s.active;
  const wasActive = state.surveyActive;
  state.surveyActive = active;
  state.lastSurvey = s;


  ["surveyCaptures", "surveyDistance", "surveySideLeft", "surveySideRight"].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.disabled = active;
  });

  if (actionBtn) {
    actionBtn.textContent = active ? "Abort survey" : "Start survey";
    actionBtn.className = active ? "btn danger wide" : "btn primary wide";
    actionBtn.title = active
      ? "Stop all movement and end the survey"
      : "Begin the survey with the settings above";
  }
  renderSurveySteps(s);

  const detail = s.phase_detail || SURVEY_PHASE_TEXT[s.phase] || "";
  const done = Number(s.captures_done || 0);
  const pct = Math.round((Number(s.progress) || 0) * 100);

  if (active) {
    box.style.display = "flex";
    chip.textContent = `Capture ${s.capture_index || 1} of ${s.captures_total || 0}`;
    chip.className = "chip green";
    if (phaseTxt) phaseTxt.textContent = detail;
    if (tag) tag.textContent = `${done} saved`;
    if (fill) fill.style.width = pct + "%";
    if (timer) {
      timer.textContent = `${Math.round(s.elapsed_s || 0)}s of about `
        + `${Math.round(s.est_total_s || 0)}s`;
    }
    if (distTxt) {
      distTxt.textContent = `${fmtMeters(s.distance_done_m)} m of `
        + `${fmtMeters(s.total_distance_m)} m`;
    }
    highlightPad(surveyPadHint(s.phase, s.side));
    if (banner && bannerText) {
      banner.className = "status-banner show blue";
      bannerText.textContent = `${detail} · press Space or Stop to take manual control.`;
    }
    return;
  }

  if (wasActive) highlightPad(null);
  if (banner) banner.className = "status-banner";

  if (s.phase === "completed" || s.phase === "aborted") {
    const ok = s.phase === "completed";
    box.style.display = "flex";
    chip.textContent = ok ? "Completed" : "Stopped";
    chip.className = ok ? "chip green" : "chip red";
    if (phaseTxt) phaseTxt.textContent = detail;
    if (tag) tag.textContent = `${done} saved`;
    if (fill) fill.style.width = (ok ? 100 : pct) + "%";
    if (timer) timer.textContent = `${Math.round(s.elapsed_s || 0)}s total`;
    if (distTxt) distTxt.textContent = `${fmtMeters(s.distance_done_m)} m driven`;
  } else {
    box.style.display = "none";
    chip.textContent = "Standby";
    chip.className = "chip gray";
  }
}
