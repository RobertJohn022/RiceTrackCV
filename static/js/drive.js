// ========================================
// DRIVE MODE
// ========================================
function setControlPanelMode(mode) {
  uiPrefs.controlPanelMode = mode;
  const isManual = mode === "manual";
  const btnM = document.getElementById("btnModeManual");
  const btnA = document.getElementById("btnModeAutomatic");
  const panM = document.getElementById("manualModePanel");
  const panA = document.getElementById("automaticModePanel");
  if (btnM) {
    btnM.classList.toggle("active", isManual);
    btnM.setAttribute("aria-pressed", isManual ? "true" : "false");
  }
  if (btnA) {
    btnA.classList.toggle("active", !isManual);
    btnA.setAttribute("aria-pressed", !isManual ? "true" : "false");
  }
  if (panM) panM.style.display = isManual ? "flex" : "none";
  if (panA) panA.style.display = isManual ? "none" : "flex";
  announceStatus(isManual ? "Manual drive mode selected" : "Automatic roving mode selected");
}

// ========================================
// DRIVE PAD
// ========================================
function highlightPad(cmd) {
  ["forward", "backward", "left", "right", "stop"].forEach(k => {
    const el = document.getElementById("pad-" + k);
    if (el) el.classList.toggle("active", k === cmd);
  });
}

let activeDriveCmd = null;

async function sendDrive(cmd) {
  if (cmd === "stop") {
    releaseDrive(true);
    return;
  }
  if (cmd === activeDriveCmd) return;
  activeDriveCmd = cmd;
  highlightPad(cmd);

  fetch("/api/drive", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ command: cmd })
  }).catch(() => {});
}

async function releaseDrive(forceStop = false) {
  if (!activeDriveCmd && !forceStop) return;
  activeDriveCmd = null;
  highlightPad(null);
  fetch("/api/drive", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ command: "stop" })
  }).catch(() => {});
}

// ========================================
// KEYBOARD CONTROLS
// ========================================
const DRIVE_KEYS = { KeyW: "forward", KeyS: "backward", KeyA: "left", KeyD: "right" };

function typingInAField() {
  return ["INPUT", "SELECT", "TEXTAREA"].includes(document.activeElement.tagName);
}

function setupKeyboardShortcuts() {
  window.addEventListener("keydown", e => {
    if (typingInAField() || state.activeTab !== "control" || e.repeat) return;
    if (e.code === "Enter") { e.preventDefault(); onCaptureBtnClick(); }
    else if (e.code === "Space") { e.preventDefault(); sendDrive("stop"); }
    else if (DRIVE_KEYS[e.code]) { e.preventDefault(); sendDrive(DRIVE_KEYS[e.code]); }
  });

  window.addEventListener("keyup", e => {
    if (typingInAField() || state.activeTab !== "control") return;
    if (DRIVE_KEYS[e.code] && DRIVE_KEYS[e.code] === activeDriveCmd) {
      e.preventDefault();
      releaseDrive(true);
    }
  });


  window.addEventListener("blur", () => releaseDrive(true));
}

// ========================================
// ESP32 COMMANDS
// ========================================
function sendEsp32Quick(act) {
  fetch("http://192.168.4.1/cmd?act=" + encodeURIComponent(act)).catch(() => {});
  announceStatus("Sent " + act + " command to ESP32");
}

function sendEsp32Turn(dir, deg) {
  fetch(`http://192.168.4.1/cmd?act=turn_deg&dir=${encodeURIComponent(dir)}&deg=${deg}`).catch(() => {});
  announceStatus(`Turning ${dir} ${deg} degrees`);
}
