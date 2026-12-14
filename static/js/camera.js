// ========================================
// CAMERA DISPLAY
// ========================================
function renderViewport() {
  const vp = document.getElementById("cameraViewport");
  const live = document.getElementById("liveStreamImg");
  const still = document.getElementById("stillImg");
  const ph = document.getElementById("cameraPlaceholder");
  const label = document.getElementById("liveViewLabel");

  if (state.liveActive && state.camConnected) {
    if (!live.src.includes("/api/video_feed")) live.src = liveStreamUrl();
    live.style.display = "block";
    still.style.display = "none";
    ph.style.display = "none";
    vp.classList.add("has-image");
    label.textContent = "Stop live view";
    return;
  }

  if (live.src) live.removeAttribute("src");
  live.style.display = "none";
  label.textContent = "Start live view";

  if (state.image) {
    const showSeg = state.showingSegmented && state.image.segmentedUrl;
    still.src = showSeg ? state.image.segmentedUrl : state.image.originalUrl;
    still.style.display = "block";
    ph.style.display = "none";
    vp.classList.add("has-image");
    vp.title = state.image.segmentedUrl ? "Click to switch between segmented and original" : "";
  } else {
    still.removeAttribute("src");
    still.style.display = "none";
    ph.style.display = "block";
    ph.textContent = state.camConnected
      ? "Camera ready. Press Capture, or click to add an image"
      : "No camera detected. Click to add image";
    vp.classList.remove("has-image");
    vp.title = "Click to upload a photo";
  }
}

function refreshSourceChip() {
  if (state.image) return;
  const chip = document.getElementById("sourceChip");
  if (chip) chip.title = state.cameraDetail || "";
  if (state.camConnected) setChip("sourceChip", state.cameraLabel || "Camera active", "green");
  else setChip("sourceChip", "No camera", "gray");
}

// ========================================
// LIVE STREAMING
// ========================================
function liveStreamUrl() {
  return `/api/video_feed?overlay=${state.liveOverlay ? 1 : 0}&t=${Date.now()}`;
}

function toggleLiveView() {
  if (state.liveActive) {
    state.liveActive = false;
    renderViewport();
    if (!state.image) setCaptureNote("Live preview stopped.");
    else refreshCaptureNote();
    announceStatus("Live view stopped");
    return;
  }
  if (!state.camConnected) {
    setCaptureNote("Camera offline. Live view is unavailable.");
    return;
  }
  state.liveActive = true;
  renderViewport();
  setCaptureNote("Live preview on. Capture a photo for full-resolution analysis.");
  announceStatus("Live view started");
}

function setLiveOverlay(on, announce = true) {
  state.liveOverlay = !!on;
  const btn = document.getElementById("liveOverlayBtn");
  if (btn) {
    btn.classList.toggle("active", state.liveOverlay);
    btn.setAttribute("aria-pressed", state.liveOverlay ? "true" : "false");
  }
  const img = document.getElementById("liveStreamImg");
  if (state.liveActive && img) img.src = liveStreamUrl();
  if (announce) {
    announceStatus(state.liveOverlay ? "Segmentation overlay on" : "Segmentation overlay off");
  }
}

function toggleLiveOverlay() {
  setLiveOverlay(!state.liveOverlay);
}

async function changeCamera(index) {
  await fetch("/api/camera/select", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ index: parseInt(index, 10) })
  });
}

// ========================================
// CAPTURE STATE
// ========================================
function setCaptureNote(text) {
  const el = document.getElementById("captureNote");
  if (el) el.textContent = text || "";
}

function isTilted() {
  const limit = state.standards.tilt || 15;
  return state.imuOk && Math.max(Math.abs(state.roll), Math.abs(state.pitch)) > limit;
}

function updateCaptureEnabled() {
  const btn = document.getElementById("captureBtn");
  if (!btn) return;
  btn.disabled = state.busy || (state.image ? state.saved : isTilted());
}

function refreshCaptureNote() {
  if (state.busy) return;
  if (!state.image) {
    if (isTilted()) setCaptureNote("Capture locked until the rover is level");
    else if (state.liveActive) setCaptureNote("Live preview on. Capture a photo for full-resolution analysis.");
    else if (state.camConnected) setCaptureNote("Ready to capture");
    else setCaptureNote("Camera offline. Upload a photo");
  } else if (state.saved) {
    setCaptureNote(state.savedNote);
  } else {
    setCaptureNote("Ready to evaluate");
  }
}

function setImageMode(active) {
  const label = document.getElementById("uploadBtnLabel");
  const icon = document.getElementById("uploadBtnIcon");
  const cap = document.getElementById("captureBtn");
  if (active) {
    label.textContent = "Cancel";
    icon.innerHTML = '<path d="M18 6 6 18M6 6l12 12"/>';
    cap.textContent = "Evaluate";
  } else {
    label.textContent = "Upload Photo";
    icon.innerHTML = '<path d="M12 15V3M7 8l5-5 5 5M4 15v4a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-4"/>';
    cap.textContent = "Capture";
  }
}

// ========================================
// UPLOAD AND CAPTURE
// ========================================
function onUploadBtnClick() {
  if (state.busy) return;
  if (state.image) cancelImage();
  else document.getElementById("photoInput").click();
}

function onViewportClick() {
  if (state.busy) return;
  if (state.liveActive) return;
  if (!state.image) {
    document.getElementById("photoInput").click();
    return;
  }
  if (!state.image.segmentedUrl) return;
  state.showingSegmented = !state.showingSegmented;
  renderViewport();
}

function onCaptureBtnClick() {
  const btn = document.getElementById("captureBtn");
  if (btn.disabled || state.busy) return;
  if (state.image) {
    if (!state.saved) evaluateImage();
    return;
  }
  capturePhoto();
}

function uploadPhotoFile(input) {
  const file = input.files && input.files[0];
  input.value = "";
  if (!file) return;
  const reader = new FileReader();
  reader.onload = () => {
    showLoadedImage({ kind: "upload", file, originalUrl: reader.result }, "Uploaded photo", "blue",
      "Photo loaded. Press Evaluate to analyze and save it.");
  };
  reader.onerror = () => setVal("telSummary", "Could not read that file.", "var(--red-text)");
  reader.readAsDataURL(file);
}

async function capturePhoto() {
  if (!state.camConnected) {
    setCaptureNote("Camera offline. Check the Pi or upload a photo.");
    return;
  }
  state.busy = true;
  state.liveActive = false;
  renderViewport();
  updateCaptureEnabled();
  setChip("statusChip", "Capturing…", "gray");
  setVal("telSummary", "Taking a photo with the camera…");
  setCaptureNote("Capturing…");
  try {
    const res = await fetch("/api/capture_still", { method: "POST" });
    const data = await res.json();
    state.busy = false;
    if (!data.ok) {
      setChip("statusChip", "Capture failed", "red");
      setVal("telSummary", data.error || "Capture failed.");
      refreshCaptureNote();
      updateCaptureEnabled();
      return;
    }
    showLoadedImage({ kind: "capture", originalUrl: data.image }, "Pi camera", "green",
      "Photo captured. Press Evaluate to analyze and save it.");
  } catch (e) {
    state.busy = false;
    setChip("statusChip", "Capture failed", "red");
    setVal("telSummary", "Could not reach the rover.");
    refreshCaptureNote();
    updateCaptureEnabled();
  }
}

function showLoadedImage(image, source, kind, message) {
  state.liveActive = false;
  state.image = image;
  state.showingSegmented = false;
  state.saved = false;
  state.savedNote = "";
  setChip("sourceChip", source, kind);
  setChip("statusChip", "Ready", "gray");
  setChip("captureIdChip", "Not saved", "gray");
  setVal("telCamera", "Loaded", "var(--good)");
  setVal("telSummary", message);
  setImageMode(true);
  renderViewport();
  updateCaptureEnabled();
  refreshCaptureNote();
}

function cancelImage() {
  state.image = null;
  state.showingSegmented = false;
  state.saved = false;
  state.savedNote = "";
  setChip("statusChip", "No image", "gray");
  setChip("captureIdChip", "Not saved", "gray");
  setVal("telCamera", "No image");
  setVal("telSummary", "");
  setImageMode(false);
  refreshSourceChip();
  renderViewport();
  updateCaptureEnabled();
  refreshCaptureNote();
}

// ========================================
// EVALUATION
// ========================================
async function evaluateImage() {
  if (!state.image) return;
  state.busy = true;
  updateCaptureEnabled();
  setChip("statusChip", "Evaluating…", "gray");
  setVal("telSummary", "Segmenting and evaluating leaf color…");
  setCaptureNote("Evaluating…");

  let data;
  try {
    let res;
    if (state.image.kind === "upload") {
      const form = new FormData();
      form.append("file", state.image.file);
      res = await fetch("/api/evaluate_upload", { method: "POST", body: form });
    } else {
      res = await fetch("/api/evaluate_pending", { method: "POST" });
    }
    data = await res.json();
  } catch (e) {
    data = { error: "Could not reach the rover. Record was not saved." };
  }
  state.busy = false;
  handleEvaluatedResult(data);
}

function handleEvaluatedResult(data) {
  if (data.error) {
    const noVeg = /vegetation/i.test(data.error);
    setChip("statusChip", noVeg ? "No vegetation" : "Evaluation error", noVeg ? "orange" : "red");
    setVal("telSummary", data.error);
    setCaptureNote(noVeg ? "Evaluation failed. Use a clearer rice-canopy photo." : "Evaluation failed.");
    updateCaptureEnabled();
    return;
  }

  state.image.segmentedUrl = data.segmented_image;
  state.showingSegmented = true;
  state.saved = true;
  renderViewport();

  const healthy = data.status === "Healthy";
  setChip("statusChip", data.status, healthy ? "green" : "red");
  setChip("captureIdChip", data.record_id, "green");
  setVal("telCamera", "Saved", "var(--good)");
  setVal("telSummary", data.summary);
  state.savedNote = data.gps
    ? "Report saved with GPS location. View results in the Records tab."
    : "Report saved without GPS location. View results in the Records tab.";
  setCaptureNote(state.savedNote);
  updateCaptureEnabled();
  announceStatus(`Saved as ${data.record_id}. Status: ${data.status}`);
}
