// ========================================
// TELEMETRY POLLING
// ========================================
async function pollTelemetry() {
  let t;
  try {
    const res = await fetch("/api/telemetry");
    if (!res.ok) throw new Error("HTTP " + res.status);
    t = await res.json();
    state.serverReachable = true;
  } catch (err) {
    state.serverReachable = false;
    applyServerUnreachable();
    return;
  }

  const wasConnected = state.camConnected;
  state.camConnected = !!t.camera_connected;
  state.cameraLabel = t.camera_label || "";
  state.cameraDetail = t.camera_detail || "";
  setVal("telCameraDevice", state.cameraDetail
    ? `${state.cameraLabel} · ${state.cameraDetail}`
    : (state.cameraLabel || "No camera"));

  if (wasConnected && !state.camConnected && state.liveActive) {
    state.liveActive = false;
    setCaptureNote("Camera disconnected. Live view stopped.");
  }

  applyAttitude(t);
  applyGps(t);
  applyMotorLink(t.motor_link || {});
  applyTopAlert(t);


  const camSel = document.getElementById("camSelector");
  if (camSel && t.camera_index !== undefined && t.camera_index !== null
      && camSel !== document.activeElement && String(t.camera_index) !== camSel.value) {
    camSel.value = String(t.camera_index);
  }

  refreshSourceChip();
  renderViewport();
  updateCaptureEnabled();
  refreshCaptureNote();

  if (t.survey_cal) state.surveyCal = t.survey_cal;

  applySurveyStatus(t.survey || {});
}

// ========================================
// TILT AND COMPASS
// ========================================
function fmtDeg(v) {
  return `${Number(v || 0).toFixed(1)}°`;
}

function applyAttitude(t) {
  state.imuOk = !!t.imu_ok;
  state.roll = state.imuOk ? Number(t.roll || 0) : 0;
  state.pitch = state.imuOk ? Number(t.pitch || 0) : 0;
  state.yaw = state.imuOk ? Number(t.yaw || 0) : 0;


  const limit = state.standards.tilt || 15;
  const tilt = Math.max(Math.abs(state.roll), Math.abs(state.pitch));
  const tiltState = document.getElementById("tiltState");

  if (tiltState) {
    if (!state.imuOk) {
      tiltState.textContent = "No IMU detected";
      tiltState.classList.remove("ok");
    } else if (tilt > limit) {
      tiltState.textContent = "Tilted";
      tiltState.classList.remove("ok");
    } else {
      tiltState.textContent = "Straight";
      tiltState.classList.add("ok");
    }
  }

  setVal("rollVal", state.imuOk ? fmtDeg(state.roll) : "—");
  setVal("pitchVal", state.imuOk ? fmtDeg(state.pitch) : "—");
  setVal("yawVal", state.imuOk ? fmtDeg(state.yaw) : "—");
}

// ========================================
// GPS
// ========================================
function applyGps(t) {
  const chip = document.getElementById("gpsTopChip");
  const label = document.getElementById("gpsStateLabel");
  state.gpsFix = t.gps_state === "fix";
  const sats = Number(t.sats || 0);
  const lat = Number(t.lat || 0);
  const lon = Number(t.lon || 0);

  if (label) {
    let text, kind;
    if (state.gpsFix) {
      text = `${lat.toFixed(5)}, ${lon.toFixed(5)}`;
      kind = "ok";
    } else if (t.gps_state === "searching") {
      text = `Acquiring fix · ${sats} sats`;
      kind = "warn";
    } else {
      text = "No GPS detected";
      kind = "";
    }
    label.textContent = text;
    label.classList.toggle("ok", kind === "ok");
    label.classList.toggle("warn", kind === "warn");
  }

  setVal("gpsLatVal", state.gpsFix ? `${lat.toFixed(5)}°` : "—");
  setVal("gpsLonVal", state.gpsFix ? `${lon.toFixed(5)}°` : "—");
  setVal("gpsSatsVal", t.gps_state === "none" ? "—" : String(sats));

  if (chip) chip.style.display = "none";
}

// ========================================
// MOTOR DRIVERS
// ========================================
function motorSideLabel(side, telemetryOk, simulating) {
  if (!side || !side.reported) {
    return { text: "Not reported", color: "var(--muted)" };
  }
  if (!telemetryOk && !simulating) {
    return { text: "Stale · no feedback", color: "var(--muted)" };
  }
  const dutyPct = Math.round(Math.abs(side.duty || 0) * 100);
  const dir = (side.direction || "stop").toUpperCase();
  if (side.enabled) {
    return { text: `Driving · ${dir} ${dutyPct}%`, color: "var(--good)" };
  }
  return { text: "Idle · 0%", color: "var(--muted)" };
}

function applyMotorLink(ml) {
  const esp = document.getElementById("telEsp32Link");
  const leftEl = document.getElementById("telLeftMotor");
  const rightEl = document.getElementById("telRightMotor");
  const chip = document.getElementById("motorLinkChip");
  if (!esp || !leftEl || !rightEl || !chip) return;

  const telemetryOk = !!ml.telemetry_ok;
  const simulating = !!ml.simulating;
  const hostAck = !!ml.host_ack;
  let espText, espColor, chipText, chipCls;

  if (simulating) {
    espText = "Simulated (no ESP32)";
    espColor = "var(--warn-text)";
    chipText = "Motors: Simulated";
    chipCls = "chip orange";
  } else if (ml.failsafe_stopped) {
    espText = "Connected · stopped by the rover safety timeout";
    espColor = "var(--warn-text)";
    chipText = "Motors: Safety stop";
    chipCls = "chip orange";
  } else if (telemetryOk && hostAck) {
    espText = "Connected · 2-way link";
    espColor = "var(--good)";
    chipText = "Motors: Online";
    chipCls = "chip green";
  } else if (telemetryOk) {
    espText = "Connected · host not acknowledged";
    espColor = "var(--warn-text)";
    chipText = "Motors: 1-way";
    chipCls = "chip orange";
  } else if (ml.esp32_connected) {
    espText = "Port open · waiting telemetry";
    espColor = "var(--warn-text)";
    chipText = "Motors: Handshake…";
    chipCls = "chip orange";
  } else {
    espText = "Disconnected";
    espColor = "var(--red-text)";
    chipText = "Motors: Offline";
    chipCls = "chip red";
  }

  esp.textContent = espText;
  esp.style.color = espColor;
  chip.textContent = chipText;
  chip.className = chipCls;

  const l = motorSideLabel(ml.left, telemetryOk, simulating);
  const r = motorSideLabel(ml.right, telemetryOk, simulating);
  leftEl.textContent = l.text;
  leftEl.style.color = l.color;
  rightEl.textContent = r.text;
  rightEl.style.color = r.color;
}

// ========================================
// STATUS STRIP
// ========================================
const STRIP_MODULES = ["raspberry_pi", "esp32"];

function missingModulesSentence(missing) {
  const names = missing.map(m => m.label || m.key);
  if (!names.length) return "";
  const list = names.length === 1
    ? names[0]
    : `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
  return `${list} not found.`;
}

function renderTopAlert(message) {
  const strip = document.getElementById("topAlertStrip");
  const stripText = document.getElementById("topAlertText");
  const stripIcon = document.getElementById("topAlertIcon");
  if (!strip || !stripText) return;

  if (message) {
    strip.className = "top-alert-strip show";
    stripText.textContent = message;
    if (stripIcon) {
      stripIcon.innerHTML = '<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/>';
    }
  } else {
    strip.className = "top-alert-strip";
    stripText.textContent = "";
  }

  if (message !== state.lastTopAlert) {
    state.lastTopAlert = message;
    if (message) announceStatus(message);
  }
}

function applyTopAlert(t) {
  const modules = Array.isArray(t.modules) ? t.modules : [];
  const watched = STRIP_MODULES
    .map(key => modules.find(m => m.key === key))
    .filter(Boolean);
  const missing = watched.filter(m => !m.present);
  state.modulesMissing = missing.map(m => m.key);

  const esp32 = modules.find(m => m.key === "esp32");
  const sessMode = document.getElementById("sessionModeLbl");
  if (sessMode) {
    sessMode.textContent = (esp32 && esp32.present) ? "ESP32 connected" : "Offline mode";
  }

  renderTopAlert(missingModulesSentence(missing));
}

function applyServerUnreachable() {
  state.modulesMissing = ["raspberry_pi", "esp32"];
  const sessMode = document.getElementById("sessionModeLbl");
  if (sessMode) sessMode.textContent = "Offline mode";
  renderTopAlert("Raspberry Pi not found. No response from the rover.");
}

// ========================================
// EXPANDABLE ROWS
// ========================================
function toggleStatusDetails(btnId, boxId) {
  const btn = document.getElementById(btnId);
  const box = document.getElementById(boxId);
  if (!btn || !box) return;
  const open = btn.getAttribute("aria-expanded") !== "true";
  btn.setAttribute("aria-expanded", open ? "true" : "false");
  box.hidden = !open;
}

function toggleTiltDetails() {
  toggleStatusDetails("tiltToggle", "tiltDetails");
}

function toggleGpsDetails() {
  toggleStatusDetails("gpsToggle", "gpsDetails");
}

function toggleHwDetails() {
  const box = document.getElementById("hwDetailsBox");
  const btn = document.getElementById("btnHwDetails");
  if (!box || !btn) return;
  const open = box.style.display === "none";
  box.style.display = open ? "flex" : "none";
  btn.setAttribute("aria-expanded", open ? "true" : "false");
}
