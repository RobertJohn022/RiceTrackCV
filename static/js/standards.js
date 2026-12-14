// ========================================
// VARIETY STATE
// ========================================
const STD_FLOAT_INPUTS = ["setSecPerMeter", "setPoleHeight", "setCamDistance"];

const stdState = {
  varieties: [],
  currentId: null,
  selectedId: null,
  saved: null,
  nameMode: null,
  busy: false,
};

function applyStandardsToUI(std) {
  state.standards = std;
  setVal("telStandard", std.variety || "—");
}

function selectedVariety() {
  return stdState.varieties.find(v => v.id === stdState.selectedId) || null;
}

// ========================================
// FORM FIELDS
// ========================================
function numVal(id) {
  const el = document.getElementById(id);
  if (!el) return null;
  const n = STD_FLOAT_INPUTS.includes(id) ? parseFloat(el.value) : parseInt(el.value, 10);
  return Number.isFinite(n) ? n : null;
}

function setNum(id, v, digits) {
  const el = document.getElementById(id);
  if (el && v !== undefined && v !== null) el.value = digits ? Number(v).toFixed(digits) : v;
}

const LCC_PANEL_UI = [
  { n: 2, name: "Panel 2 · Yellowish" },
  { n: 3, name: "Panel 3 · Yellow Green" },
  { n: 4, name: "Panel 4 · Healthy Green" },
  { n: 5, name: "Panel 5 · Dark Green" },
];

function readPanels() {
  const out = {};
  LCC_PANEL_UI.forEach(({ n }) => { out[n] = [numVal(`stdP${n}Lo`), numVal(`stdP${n}Hi`)]; });
  return out;
}

function readStandardsForm() {
  const p5 = document.getElementById("stdP5Healthy");
  return {
    panels: readPanels(),
    p5_healthy: p5 ? p5.checked : true,
    height_lo: numVal("stdHeightLo"), height_hi: numVal("stdHeightHi"),
    color_weight: numVal("stdColorWeight"),
  };
}

function fillPanels(panels) {
  if (!panels) return;
  LCC_PANEL_UI.forEach(({ n }) => {
    const band = panels[n] || panels[String(n)];
    if (band) { setNum(`stdP${n}Lo`, band[0]); setNum(`stdP${n}Hi`, band[1]); }
  });
}

function fillVarietyForm(v) {
  if (!v) return;
  fillPanels(v.panels);
  const p5 = document.getElementById("stdP5Healthy");
  if (p5) p5.checked = v.p5_healthy !== false;
  setNum("stdHeightLo", v.height[0]); setNum("stdHeightHi", v.height[1]);
  setNum("stdColorWeight", v.color_weight !== undefined ? v.color_weight : 70);
}

function standardsDirty() {
  return !!stdState.saved
    && JSON.stringify(readStandardsForm()) !== JSON.stringify(stdState.saved);
}

// ========================================
// BUTTON STATES
// ========================================
function showStdError(msg) {
  const box = document.getElementById("stdError");
  if (!box) return;
  box.textContent = msg || "";
  box.style.display = msg ? "block" : "none";
}

function renderVarietySelect() {
  const sel = document.getElementById("stdVariety");
  if (!sel) return;
  sel.innerHTML = "";
  stdState.varieties.forEach(v => {
    const opt = document.createElement("option");
    opt.value = String(v.id);
    opt.textContent = v.is_current ? `${v.name} · current` : v.name;
    sel.appendChild(opt);
  });
  if (stdState.selectedId !== null) sel.value = String(stdState.selectedId);
}

function refreshStandardsStatus() {
  const v = selectedVariety();
  const dirty = standardsDirty();
  const busy = stdState.busy;

  const save = document.getElementById("saveStdBtn");
  const discard = document.getElementById("varietyDiscardBtn");
  const makeCurrent = document.getElementById("varietyCurrentBtn");
  const del = document.getElementById("varietyDeleteBtn");
  const rename = document.getElementById("varietyRenameBtn");
  const currentTag = document.getElementById("varietyCurrentTag");
  if (save) save.disabled = busy || !dirty;
  if (discard) { discard.hidden = !dirty; discard.disabled = busy; }
  if (rename) rename.disabled = busy || !v;
  if (makeCurrent) {
    makeCurrent.hidden = !v || v.is_current;
    makeCurrent.disabled = busy;
    makeCurrent.title = "Judge new evaluations against this variety";
  }
  if (currentTag) currentTag.hidden = !(v && v.is_current);
  if (del) {
    const blocked = !v || v.is_current || (v.record_count || 0) > 0;
    del.disabled = busy || blocked;
    del.title = !v ? "" : v.is_current
      ? "Set another variety as current before deleting this one"
      : (v.record_count || 0) > 0
        ? "Kept because records were judged against it. Rename it instead."
        : "Delete this variety";
  }
}

function updateStandardsPreview() {
  const p5 = document.getElementById("stdP5Healthy");
  const label = document.getElementById("stdP5Label");
  if (p5 && label) label.classList.toggle("std-healthy", p5.checked);

  const cw = numVal("stdColorWeight"), hw = document.getElementById("stdHeightWeight");
  if (hw) hw.textContent = cw === null ? "—" : String(100 - cw);
  refreshStandardsStatus();
}

// ========================================
// LOADING
// ========================================
async function loadStandardsTab(selectId) {
  try {
    const [vres, std] = await Promise.all([
      stdFetch("/api/varieties"),
      stdFetch("/api/standards"),
    ]);
    stdState.varieties = vres.varieties || [];
    stdState.currentId = vres.current_id;
    const want = selectId !== undefined ? selectId : stdState.selectedId;
    stdState.selectedId = stdState.varieties.some(v => v.id === want) ? want : vres.current_id;

    renderVarietySelect();
    fillVarietyForm(selectedVariety());
    stdState.saved = readStandardsForm();
    applyStandardsToUI(std);
    if (std.sec_per_meter !== undefined) applySecPerMeter(std.sec_per_meter);
    showStdError("");
  } catch (err) {
    showStdError(`Could not load the standards: ${err.message}`);
  }
  updateStandardsPreview();
}

function onVarietySelected(value) {
  const id = parseInt(value, 10);
  if (id === stdState.selectedId) return;
  if (standardsDirty() && !confirm("Discard the unsaved changes to this variety?")) {
    renderVarietySelect();
    return;
  }
  cancelVarietyName();
  stdState.selectedId = id;
  fillVarietyForm(selectedVariety());

  const f = readStandardsForm();
  stdState.saved = Object.assign({}, stdState.saved, {
    panels: f.panels, p5_healthy: f.p5_healthy, color_weight: f.color_weight,
    height_lo: f.height_lo, height_hi: f.height_hi,
  });
  endLccCalibration();
  showStdError("");
  updateStandardsPreview();
}

// ========================================
// ADD AND RENAME A VARIETY
// ========================================
function beginVarietyName(mode) {
  const v = selectedVariety();
  if (mode === "rename" && !v) return;
  stdState.nameMode = mode;
  const editor = document.getElementById("varietyNameEditor");
  const input = document.getElementById("varietyNameInput");
  const label = document.getElementById("varietyNameLabel");
  const ok = document.getElementById("varietyNameOk");
  if (!editor || !input) return;
  editor.hidden = false;
  if (mode === "add") {
    label.textContent = "New variety name";
    ok.textContent = "Create";
    input.value = "";
    input.placeholder = "e.g. NSIC Rc 160 (Tubigan 14)";
  } else {
    label.textContent = "Rename variety";
    ok.textContent = "Rename";
    input.value = v.name;
    input.placeholder = "";
  }
  showStdError("");
  input.focus();
  if (input.select) input.select();
}

function cancelVarietyName() {
  stdState.nameMode = null;
  const editor = document.getElementById("varietyNameEditor");
  if (editor) editor.hidden = true;
}

function onVarietyNameKey(e) {
  if (e.key === "Enter") { e.preventDefault(); confirmVarietyName(); }
  else if (e.key === "Escape") { e.preventDefault(); cancelVarietyName(); }
}

async function confirmVarietyName() {
  const input = document.getElementById("varietyNameInput");
  const name = (input ? input.value : "").trim();
  if (!name) { showStdError("Give the variety a name."); return; }
  const f = readStandardsForm();
  stdState.busy = true; refreshStandardsStatus();
  try {
    if (stdState.nameMode === "add") {

      const data = await stdFetch("/api/varieties", jsonBody("POST", {
        name, panels: f.panels, p5_healthy: f.p5_healthy,
        height_lo: f.height_lo, height_hi: f.height_hi, color_weight: f.color_weight,
      }));
      cancelVarietyName();
      await loadStandardsTab(data.variety.id);
      announceStatus(`Added ${data.variety.name}`);
    } else if (stdState.nameMode === "rename") {

      const v = selectedVariety();
      const data = await stdFetch(`/api/varieties/${v.id}`, jsonBody("PUT", { name }));
      cancelVarietyName();
      const keep = readStandardsForm();
      await loadStandardsTab(v.id);
      fillVarietyForm(Object.assign({}, data.variety, {
        panels: keep.panels, p5_healthy: keep.p5_healthy, color_weight: keep.color_weight,
        height: [keep.height_lo, keep.height_hi],
      }));
      announceStatus(`Renamed to ${data.variety.name}`);
    }
  } catch (err) {
    showStdError(err.message);
  } finally {
    stdState.busy = false;
    updateStandardsPreview();
  }
}

// ========================================
// SAVING
// ========================================
function validateStandardsForm(f) {
  for (const { n, name } of LCC_PANEL_UI) {
    const [lo, hi] = f.panels[n];
    if (lo === null || hi === null || lo < 0 || hi > 179) return `${name} must stay within hue 0 to 179.`;
    if (lo > hi) return `${name}: the low hue is above the high hue.`;
  }
  for (let i = 1; i < LCC_PANEL_UI.length; i++) {
    const below = LCC_PANEL_UI[i - 1], above = LCC_PANEL_UI[i];
    if (f.panels[above.n][0] <= f.panels[below.n][1]) {
      return `${above.name} must start above ${below.name} (which ends at ${f.panels[below.n][1]}).`;
    }
  }
  for (const key of ["height_lo", "height_hi"]) {
    const v = f[key];
    if (v === null || v < 10 || v > 250) return "Height must be between 10 and 250 cm.";
  }
  if (f.height_lo > f.height_hi) return "The lowest healthy height is above the highest.";
  if (f.color_weight === null || f.color_weight < 21 || f.color_weight > 79) {
    return "Leaf color weight must be between 21 and 79%, so both color and height count.";
  }
  return "";
}

async function saveStandardsTab() {
  const v = selectedVariety();
  const f = readStandardsForm();
  const problem = validateStandardsForm(f);
  if (problem) { showStdError(problem); return false; }
  showStdError("");
  stdState.busy = true; refreshStandardsStatus();
  try {
    if (v) {
      await stdFetch(`/api/varieties/${v.id}`, jsonBody("PUT", {
        name: v.name, panels: f.panels, p5_healthy: f.p5_healthy,
        height_lo: f.height_lo, height_hi: f.height_hi, color_weight: f.color_weight,
      }));
    }
    await loadStandardsTab(v ? v.id : undefined);
    const btn = document.getElementById("saveStdBtn");
    if (btn) { btn.textContent = "Saved"; setTimeout(() => { btn.textContent = "Save"; }, 1200); }
    announceStatus(v ? `Saved ${v.name}` : "Saved");
    return true;
  } catch (err) {
    showStdError(err.message);
    return false;
  } finally {
    stdState.busy = false;
    updateStandardsPreview();
  }
}

async function setSelectedAsCurrent() {
  const v = selectedVariety();
  if (!v || v.is_current) return;

  if (standardsDirty() && !(await saveStandardsTab())) return;
  stdState.busy = true; refreshStandardsStatus();
  try {
    await stdFetch(`/api/varieties/${v.id}/current`, { method: "POST" });
    await loadStandardsTab(v.id);
    announceStatus(`${v.name} is now the current standard`);
  } catch (err) {
    showStdError(err.message);
  } finally {
    stdState.busy = false;
    updateStandardsPreview();
  }
}

async function deleteSelectedVariety() {
  const v = selectedVariety();
  if (!v) return;
  if (!confirm(`Delete ${v.name}? This cannot be undone.`)) return;
  stdState.busy = true; refreshStandardsStatus();
  try {
    await stdFetch(`/api/varieties/${v.id}`, { method: "DELETE" });
    await loadStandardsTab(stdState.currentId);
    announceStatus(`Deleted ${v.name}`);
  } catch (err) {
    showStdError(err.message);
  } finally {
    stdState.busy = false;
    updateStandardsPreview();
  }
}

function discardStandardsChanges() {
  if (!stdState.saved) return;
  fillVarietyForm(Object.assign({}, selectedVariety(), {
    panels: stdState.saved.panels,
    p5_healthy: stdState.saved.p5_healthy,
    color_weight: stdState.saved.color_weight,
    height: [stdState.saved.height_lo, stdState.saved.height_hi],
  }));
  showStdError("");
  endLccCalibration();
  updateStandardsPreview();
}

// ========================================
// LEAF COLOR CHART CALIBRATION
// ========================================
function setLccNote(text) {
  const note = document.getElementById("lccCalNote");
  if (!note) return;
  note.textContent = text || "";
  note.hidden = !text;
}

function beginLccCalibration() {
  const row = document.getElementById("lccCalRow");
  if (row) row.hidden = false;
  setLccNote("Lay the chart flat on white paper, in shade, and fill the frame.");
  showStdError("");
}

function endLccCalibration() {
  const row = document.getElementById("lccCalRow");
  if (row) row.hidden = true;
  setLccNote("");
}

async function runLccCalibration(file) {
  if (file === undefined) return;
  showStdError("");
  setLccNote("Measuring the chart…");
  stdState.busy = true; refreshStandardsStatus();
  try {
    let opts = { method: "POST" };
    if (file) {
      const form = new FormData();
      form.append("file", file);
      opts = { method: "POST", body: form };
    }
    const data = await stdFetch("/api/lcc_calibration", opts);
    fillPanels(data.bands);
    const row = document.getElementById("lccCalRow");
    if (row) row.hidden = true;
    const hues = data.panels.map(p => Math.round(p.hue)).join(" · ");
    const extra = (data.warnings || []).join(" ");
    setLccNote(`Chart hues ${hues}. Review the bands, then Save.${extra ? " " + extra : ""}`);
  } catch (err) {
    setLccNote("");
    showStdError(err.message);
  } finally {
    stdState.busy = false;
    updateStandardsPreview();
  }
}
