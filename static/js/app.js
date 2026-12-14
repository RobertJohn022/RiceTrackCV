// ========================================
// SHARED STATE
// ========================================
let state = {
  activeTab: "control",
  liveOverlay: false,
  liveActive: false,
  camConnected: false,
  cameraLabel: "",
  cameraDetail: "",
  imuOk: false,
  roll: 0, pitch: 0, yaw: 0,
  gpsFix: false,
  modulesMissing: [],
  lastTopAlert: "",
  serverReachable: true,
  surveyActive: false,
  surveyCal: null,
  lastSurvey: null,


  image: null,
  showingSegmented: false,
  saved: false,
  busy: false,
  savedNote: "",
  standards: { hue: [48, 75], height: [98, 101], gps_n: 5, tilt: 15 },
};

let uiPrefs = { controlPanelMode: "manual" };

// ========================================
// HELPERS
// ========================================
function setChip(id, text, kind) {
  const el = document.getElementById(id);
  if (!el) return;
  el.textContent = text;
  el.className = "chip " + kind;
}

function setVal(id, text, color) {
  const el = document.getElementById(id);
  if (!el) return;
  el.textContent = text;
  el.style.color = color || "";
}

function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, ch => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));
}

function statusSpan(text, good) {
  return `<span class="${good ? "ok-text" : "bad-text"}">${escapeHtml(text)}</span>`;
}

function jsonBody(method, payload) {
  return { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) };
}

async function stdFetch(url, opts) {
  const res = await fetch(url, opts);
  let data = {};
  try { data = await res.json(); } catch (err) {  }
  if (!res.ok || data.ok === false) throw new Error(data.error || `Request failed (${res.status})`);
  return data;
}

function announceStatus(msg) {
  const el = document.getElementById("a11yAnnouncer");
  if (!el) return;
  el.textContent = "";
  setTimeout(() => { el.textContent = msg; }, 30);
}

// ========================================
// DIALOGS
// ========================================
function initUiPrefs() {

  ["mobileNavDrawer", "settingsDialog"].forEach(id => {
    const dlg = document.getElementById(id);
    if (dlg) {
      dlg.addEventListener("click", e => {
        if (e.target === dlg) dlg.close();
      });
    }
  });
}

function openMobileDrawer() {
  const dlg = document.getElementById("mobileNavDrawer");
  const btn = document.getElementById("mobileMenuOpenBtn");
  if (dlg && !dlg.open) {
    dlg.showModal();
    if (btn) btn.setAttribute("aria-expanded", "true");
  }
}

function closeMobileDrawer() {
  const dlg = document.getElementById("mobileNavDrawer");
  const btn = document.getElementById("mobileMenuOpenBtn");
  if (dlg && dlg.open) dlg.close();
  if (btn) btn.setAttribute("aria-expanded", "false");
}

function openSettingsDialog() {
  const dlg = document.getElementById("settingsDialog");
  if (dlg && !dlg.open) dlg.showModal();
  loadRoverSettings();
}

function closeSettingsDialog() {
  const dlg = document.getElementById("settingsDialog");
  if (dlg && dlg.open) dlg.close();
}

// ========================================
// TAB NAVIGATION
// ========================================
function switchTab(tabName) {
  state.activeTab = tabName;
  document.querySelectorAll(".nav-btn").forEach(b => {
    const isActive = b.dataset.tab === tabName;
    b.classList.toggle("active", isActive);
    if (isActive) {
      b.setAttribute("aria-current", "page");
    } else {
      b.removeAttribute("aria-current");
    }
  });
  document.querySelectorAll(".tab-pane").forEach(p => {
    p.classList.toggle("active", p.id === "tab-" + tabName);
  });
  if (tabName === "standards" && !standardsDirty()) loadStandardsTab();
  const titles = {
    control: "Control",
    map: "Field Map",
    records: "Records",
    validation: "Validation",
    standards: "Standards"
  };
  const titleText = titles[tabName] || "RiceTrack";
  document.getElementById("pageTitle").textContent = titleText;
  document.title = `${titleText} | RiceTrack`;
  const mobTitle = document.getElementById("mobilePageTitle");
  if (mobTitle) mobTitle.textContent = "· " + titleText;

  if (tabName === "map") {
    loadFieldMap();
  } else if (tabName === "records") {
    loadRecords();
  } else if (tabName === "validation") {
    loadValidation();
  } else if (tabName === "standards") {
  }
  announceStatus("Switched to " + titleText);
}

// ========================================
// STARTUP
// ========================================
async function initApp() {
  initUiPrefs();
  setLiveOverlay(state.liveOverlay, false);


  await loadStandardsTab();
  window.addEventListener("beforeunload", e => {
    if (standardsDirty()) { e.preventDefault(); e.returnValue = ""; }
  });


  setSurveySide("left");
  refreshSurveyTotals();


  setInterval(pollTelemetry, 500);
  pollTelemetry();

  setupKeyboardShortcuts();
}

window.addEventListener("DOMContentLoaded", initApp);
