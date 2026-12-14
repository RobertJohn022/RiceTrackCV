// ========================================
// ROVER SETTINGS
// ========================================
const ROVER_FIELDS = {
  pole:            { id: "setPoleHeight",  lo: 0.3, hi: 3,  digits: 1, label: "Camera height",    unit: "m",   msg: "roverCamMsg" },
  camera_distance: { id: "setCamDistance", lo: 0.2, hi: 5,  digits: 1, label: "Distance to crops", unit: "m",   msg: "roverCamMsg" },
  camera_tilt:     { id: "setCamTilt",     lo: 0,   hi: 60, digits: 0, label: "Camera tilt",       unit: "° down", msg: "roverCamMsg" },

  crop_offset:     { id: "setCropOffset",  lo: -100, hi: 200, digits: 0, label: "Crops below rover ground", unit: "cm", msg: "roverCamMsg", scale: 100 },
  tilt:            { id: "setTilt",        lo: 1,   hi: 45, digits: 0, label: "Max tilt",          unit: "°",   msg: "roverDriveMsg" },
  sec_per_meter:   { id: "setSecPerMeter", lo: 0.5, hi: 30, digits: 1, label: "Speed factor",      unit: "s/m", msg: "roverDriveMsg" },
};

const roverState = { saved: {}, vfov: 48.8 };

function setRoverMsg(id, text) {
  const el = document.getElementById(id);
  if (el) el.textContent = text || "";
}

function fillRoverField(key, value) {
  const f = ROVER_FIELDS[key], el = document.getElementById(f.id);
  if (el && value !== undefined && value !== null) {
    const shown = Number(value) * (f.scale || 1);
    el.value = f.digits ? shown.toFixed(f.digits) : String(Math.round(shown));
  }
}

async function loadRoverSettings() {
  try {
    const [rover, std] = await Promise.all([stdFetch("/api/rover_settings"), stdFetch("/api/standards")]);
    Object.keys(ROVER_FIELDS).forEach(k => { roverState.saved[k] = rover[k]; fillRoverField(k, rover[k]); });
    if (rover.camera_vfov) roverState.vfov = rover.camera_vfov;
    applyStandardsToUI(std);
    setRoverMsg("roverCamMsg", ""); setRoverMsg("roverDriveMsg", "");
  } catch (err) {
    setRoverMsg("roverCamMsg", `Could not load the rover settings: ${err.message}`);
  }
  updateHeightWindow();
}

async function saveRoverSetting(key) {
  const f = ROVER_FIELDS[key], el = document.getElementById(f.id);
  if (!el) return;
  const val = parseFloat(el.value);
  if (!Number.isFinite(val) || val < f.lo || val > f.hi) {
    setRoverMsg(f.msg, `${f.label} must be between ${f.lo} and ${f.hi} ${f.unit}.`);
    fillRoverField(key, roverState.saved[key]);
    updateHeightWindow();
    return;
  }
  const stored = val / (f.scale || 1);
  try {
    await stdFetch("/api/rover_settings", jsonBody("POST", { [key]: stored }));
    roverState.saved[key] = stored;
    fillRoverField(key, stored);
    setRoverMsg(f.msg, "");
    if (key === "sec_per_meter") applySecPerMeter(val);
    announceStatus(`${f.label} saved`);
  } catch (err) {
    setRoverMsg(f.msg, err.message);
    fillRoverField(key, roverState.saved[key]);
  }
  updateHeightWindow();
}

// ========================================
// MEASURABLE HEIGHT
// ========================================
function measurableHeightCm(poleM, distM, vfovDeg, tiltDeg, offsetM) {
  if (!(poleM > 0) || !(distM > 0) || !(vfovDeg > 0)) return null;
  const rad = d => d * Math.PI / 180;
  const topAngle = tiltDeg - vfovDeg / 2;
  const top = (poleM - distM * Math.tan(rad(topAngle)) + offsetM) * 100;
  const floor = (poleM + offsetM) * 100;
  return [Math.max(0, Math.round(floor)), Math.floor(top)];
}

function updateHeightWindow() {
  const el = document.getElementById("setHeightWindow");
  if (!el) return;
  const r = roverState.saved;
  const w = measurableHeightCm(r.pole, r.camera_distance, roverState.vfov,
                               r.camera_tilt || 0, r.crop_offset || 0);
  if (!w) { el.textContent = "—"; el.classList.remove("bad"); el.title = ""; return; }
  el.textContent = `${w[0]}–${w[1]} cm`;
  const h = state.standards && state.standards.height;
  const bad = !!h && (h[0] <= w[0] || h[1] > w[1]);
  el.classList.toggle("bad", bad);
  el.title = bad ? `${state.standards.variety}'s healthy height (${h[0]}–${h[1]} cm) is outside this range` : "";
}
