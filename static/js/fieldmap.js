// ========================================
// MAP SETUP
// ========================================
const MAP_COLORS = { "Healthy": "#3fb950", "Needs Inspection": "#f85149", "No data": "#8b949e" };

const LABEL_MIN_ZOOM = 21;

const mapState = {
  map: null,
  plotLayer: null,
  pinLayer: null,
  draftLayer: null,
  data: null,
  siteId: null,
  selectedId: null,
  editingId: null,
  editingSite: null,
  formOpen: false,
  siteFormOpen: false,
  fitted: false,
};

function setupLeafletMap() {
  if (mapState.map || typeof L === "undefined") return;
  const map = L.map("fieldMap", { zoomControl: true, maxZoom: 22 });



  const satellite = L.tileLayer(
    "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
    { maxNativeZoom: 18, maxZoom: 22, attribution: "Tiles &copy; Esri" });
  const streets = L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png",
    { maxNativeZoom: 19, maxZoom: 22, attribution: "&copy; OpenStreetMap contributors" });
  satellite.addTo(map);
  L.control.layers({ "Satellite": satellite, "Streets": streets }, null, { position: "topright" }).addTo(map);
  L.control.scale({ imperial: false }).addTo(map);
  mapState.plotLayer = L.layerGroup().addTo(map);
  mapState.pinLayer = L.layerGroup().addTo(map);
  mapState.draftLayer = L.layerGroup().addTo(map);
  map.on("click", onMapClick);

  map.on("zoomend", () => {
    map.getContainer().classList.toggle("hide-plot-labels", map.getZoom() < LABEL_MIN_ZOOM);
  });
  map.setView([15.67135, 120.8953], 18);
  mapState.map = map;
}

// ========================================
// LOADING THE MAP
// ========================================
async function loadFieldMap() {
  setupLeafletMap();
  if (mapState.map) setTimeout(() => mapState.map.invalidateSize(), 50);
  const sel = document.getElementById("mapDateFilter");
  const qs = new URLSearchParams();
  if (sel && sel.value) qs.set("date", sel.value);
  if (mapState.siteId !== null) qs.set("site", mapState.siteId);
  try {
    const res = await fetch("/api/map?" + qs.toString());
    mapState.data = await res.json();
  } catch (err) {
    setVal("mapSummary", "Could not load the map data.");
    return;
  }

  mapState.siteId = mapState.data.site_id;
  fillMapSites();
  fillMapDates();
  drawPlots();
  if (mapState.selectedId !== null && !mapState.formOpen) showPlotDetails(mapState.selectedId);
}

function fillMapSites() {
  const sel = document.getElementById("mapSiteFilter");
  const fields = (mapState.data && mapState.data.sites) || [];
  sel.innerHTML = "";
  fields.forEach(f => {
    const opt = document.createElement("option");
    opt.value = String(f.id);
    opt.textContent = f.name;
    sel.appendChild(opt);
  });
  sel.disabled = fields.length < 2;
  if (mapState.siteId !== null) sel.value = String(mapState.siteId);
  document.getElementById("mapAddPlotBtn").disabled = !fields.length;
  document.getElementById("mapEditSiteBtn").disabled = !fields.length;
}

function currentSite() {
  const fields = (mapState.data && mapState.data.sites) || [];
  return fields.find(f => f.id === mapState.siteId) || null;
}

async function changeMapSite(value) {
  mapState.siteId = parseInt(value, 10);
  mapState.selectedId = null;
  mapState.fitted = false;
  closeMapPanel();
  await loadFieldMap();
}

function fillMapDates() {
  const sel = document.getElementById("mapDateFilter");
  const d = mapState.data;
  sel.innerHTML = "";
  if (!d.dates.length) {
    sel.innerHTML = "<option value=''>No inspections yet</option>";
    sel.disabled = true;
  } else {
    sel.disabled = false;
    d.dates.forEach(day => {
      const opt = document.createElement("option");
      opt.value = day;
      opt.textContent = formatDay(day);
      sel.appendChild(opt);
    });
    sel.value = d.date;
  }
  const done = d.plots.filter(p => p.latest).length;
  const n = d.plots.length;
  let text = `${done} of ${n} plot${n === 1 ? "" : "s"} inspected`;
  if (d.unassigned) text += ` · ${d.unassigned} capture${d.unassigned === 1 ? "" : "s"} outside any plot`;
  if (!n) text = "No plots in this site yet";
  else if (!d.dates.length) text = `${n} plot${n === 1 ? "" : "s"}`;
  setVal("mapSummary", text);
}

function formatDay(day) {
  const dt = new Date(day + "T00:00:00");
  return dt.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
}

// ========================================
// DRAWING PLOTS
// ========================================
function plotStatus(p) {
  if (!p.latest) return "No data";
  return p.latest.status === "Healthy" ? "Healthy" : "Needs Inspection";
}

function drawPlots() {
  if (!mapState.map) return;
  const d = mapState.data;
  mapState.plotLayer.clearLayers();
  const bounds = [];

  if (d.path && d.path.length > 1) {
    L.polyline(d.path, { color: "#58a6ff", weight: 3, dashArray: "6 6", interactive: false })
      .addTo(mapState.plotLayer);
  }

  d.plots.forEach(p => {
    const st = plotStatus(p);
    const color = MAP_COLORS[st];
    const shape = L.polygon(p.corners, {
      color: p.id === mapState.selectedId ? "#ffffff" : color,
      weight: p.id === mapState.selectedId ? 3 : 2,
      fillColor: color,
      fillOpacity: 0.35,
    });
    const c = p.latest;

    const variety = p.variety ? p.variety.split(" (")[0] : "No variety";
    const label = `<b>${escapeHtml(p.name)}</b><br>${escapeHtml(variety)}` +
      `<br>Color: ${c ? c.color : "No data"}<br>Height: ${c ? c.height : "No data"}`;
    shape.bindTooltip(label, { permanent: true, direction: "center", className: "plot-label" });
    shape.on("click", e => {
      L.DomEvent.stopPropagation(e);
      if (mapState.formOpen) { onMapClick(e); return; }
      showPlotDetails(p.id);
    });
    shape.addTo(mapState.plotLayer);
    p.corners.forEach(pt => bounds.push(pt));
  });


  mapState.pinLayer.clearLayers();
  (d.pins || []).forEach(pin => {
    const ok = pin.status === "Healthy";
    const dot = L.circleMarker([pin.lat, pin.lon], {
      radius: 6, weight: 2, color: "#ffffff",
      fillColor: ok ? MAP_COLORS["Healthy"] : MAP_COLORS["Needs Inspection"], fillOpacity: 1,
    });
    dot.bindTooltip(`${escapeHtml(pin.id)} · ${pin.time}<br>${escapeHtml(pin.plot)} · ` +
                    `${ok ? "Healthy" : "Needs inspection"}`, { direction: "top" });
    dot.on("click", e => {
      L.DomEvent.stopPropagation(e);
      if (mapState.formOpen) { onMapClick(e); return; }
      const owner = d.plots.find(p => p.captures.some(c => c.id === pin.id));
      if (owner) showPlotDetails(owner.id);
      else { switchTab("records"); setTimeout(() => expandRecordById(pin.id), 400); }
    });
    dot.addTo(mapState.pinLayer);
  });



  if (!mapState.fitted) {
    const target = bounds.length ? bounds : (d.path || []);
    if (target.length) mapState.map.fitBounds(target, { padding: [40, 40], maxZoom: 21 });
    mapState.fitted = true;
  }
}

// ========================================
// PLOT DETAILS
// ========================================
function showPlotDetails(plotId) {
  const p = mapState.data && mapState.data.plots.find(x => x.id === plotId);
  if (!p) { closeMapPanel(); return; }
  mapState.selectedId = plotId;
  mapState.formOpen = false;
  mapState.siteFormOpen = false;
  document.getElementById("mapPanel").hidden = false;
  document.getElementById("siteForm").hidden = true;
  document.getElementById("plotForm").hidden = true;
  document.getElementById("plotDetails").hidden = false;

  const c = p.latest;
  setVal("pdName", p.name);
  setVal("pdVariety", p.variety || "No variety");
  setVal("pdTime", c ? `${formatDay(mapState.data.date)}, ${c.time}` : "No capture this day");
  document.getElementById("pdColor").innerHTML = c
    ? statusSpan(c.color_detail, c.color === "Healthy") : "No data";
  document.getElementById("pdHeight").innerHTML = !c ? "No data"
    : c.height_cm === null ? "Not measured"
    : statusSpan(`${c.height_detail} (${c.height_cm.toFixed(0)} cm)`, c.height === "Healthy");
  document.getElementById("pdStatus").innerHTML = c
    ? statusSpan(`${c.status}${c.health_index != null ? ` · HI ${Math.round(c.health_index)}%` : ""}`,
                 c.status === "Healthy")
    : "No data";

  setVal("pdCapturesTitle", `Captures this day (${p.captures.length})`);
  const list = document.getElementById("pdCaptures");
  list.innerHTML = "";
  p.captures.forEach(cap => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "map-capture";
    btn.title = "Open in Records";
    btn.innerHTML = `<span>${cap.time} · ${escapeHtml(cap.id)}</span>` +
      statusSpan(cap.status === "Healthy" ? "Healthy" : "Needs inspection", cap.status === "Healthy");
    btn.onclick = () => {
      switchTab("records");
      setTimeout(() => expandRecordById(cap.id), 400);
    };
    list.appendChild(btn);
  });
  drawPlots();
}

function closeMapPanel() {
  mapState.selectedId = null;
  mapState.formOpen = false;
  mapState.siteFormOpen = false;
  mapState.editingId = null;
  mapState.editingSite = null;
  document.getElementById("mapPanel").hidden = true;
  document.getElementById("siteForm").hidden = true;
  if (mapState.draftLayer) mapState.draftLayer.clearLayers();
  if (mapState.data) drawPlots();
}

// ========================================
// ADD AND EDIT A PLOT
// ========================================
function openPlotForm(plotId) {
  const p = plotId !== null && mapState.data ? mapState.data.plots.find(x => x.id === plotId) : null;
  mapState.editingId = p ? p.id : null;
  mapState.formOpen = true;
  mapState.siteFormOpen = false;
  document.getElementById("mapPanel").hidden = false;
  document.getElementById("siteForm").hidden = true;
  document.getElementById("plotDetails").hidden = true;
  document.getElementById("plotForm").hidden = false;
  const site = currentSite();
  setVal("pfTitle", p ? `Edit ${p.name}`
                      : (site ? `Add plot to ${site.name}` : "Add plot"));
  showPlotError("");

  const varSel = document.getElementById("pfVariety");
  varSel.innerHTML = "<option value=''>No variety</option>";
  ((mapState.data && mapState.data.varieties) || []).forEach(v => {
    const opt = document.createElement("option");
    opt.value = String(v.id);
    opt.textContent = v.name;
    varSel.appendChild(opt);
  });
  document.getElementById("pfName").value = p ? p.name : "";
  varSel.value = p && p.variety_id ? String(p.variety_id) : "";
  document.getElementById("pfCorners").value = p
    ? p.corners.map(c => `${c[0]}, ${c[1]}`).join("\n") : "";
  drawDraftPlot();
  document.getElementById("pfName").focus();
}

function readCorners() {
  return document.getElementById("pfCorners").value
    .split("\n").map(line => line.trim()).filter(Boolean)
    .map(line => line.split(",").map(v => parseFloat(v)));
}

function drawDraftPlot() {
  if (!mapState.draftLayer) return;
  mapState.draftLayer.clearLayers();
  const pts = readCorners().filter(c => c.length === 2 && c.every(Number.isFinite));
  pts.forEach(pt => L.circleMarker(pt, { radius: 4, color: "#ffffff", weight: 2 }).addTo(mapState.draftLayer));
  if (pts.length >= 2) {
    L.polygon(pts, { color: "#ffffff", weight: 2, dashArray: "4 4", fillOpacity: 0.1, interactive: false })
      .addTo(mapState.draftLayer);
  }
}

function onMapClick(e) {
  if (!mapState.formOpen) return;
  const box = document.getElementById("pfCorners");
  const line = `${e.latlng.lat.toFixed(6)}, ${e.latlng.lng.toFixed(6)}`;
  box.value = box.value.trim() ? box.value.trim() + "\n" + line : line;
  drawDraftPlot();
}

function undoCorner() {
  const box = document.getElementById("pfCorners");
  const lines = box.value.trim().split("\n");
  lines.pop();
  box.value = lines.join("\n");
  drawDraftPlot();
}

function showPlotError(msg) {
  const box = document.getElementById("pfError");
  box.textContent = msg || "";
  box.style.display = msg ? "block" : "none";
}

async function savePlotForm() {
  const corners = readCorners();
  if (corners.some(c => c.length !== 2 || !c.every(Number.isFinite))) {
    showPlotError("Write each corner as: latitude, longitude");
    return;
  }
  const varietyVal = document.getElementById("pfVariety").value;
  const body = {
    name: document.getElementById("pfName").value,
    corners: corners,
    variety_id: varietyVal ? parseInt(varietyVal, 10) : null,
    site_id: mapState.siteId,
  };
  const id = mapState.editingId;
  try {
    const data = await stdFetch(id === null ? "/api/plots" : `/api/plots/${id}`,
                                jsonBody(id === null ? "POST" : "PUT", body));
    mapState.draftLayer.clearLayers();
    mapState.formOpen = false;
    mapState.selectedId = data.plot.id;
    await loadFieldMap();
    showPlotDetails(data.plot.id);
    announceStatus(`Saved ${data.plot.name}`);
  } catch (err) {
    showPlotError(err.message);
  }
}

async function deleteSelectedPlot() {
  const p = mapState.data.plots.find(x => x.id === mapState.selectedId);
  if (!p || !confirm(`Delete ${p.name}? Its captures stay in Records.`)) return;
  try {
    await stdFetch(`/api/plots/${p.id}`, { method: "DELETE" });
    closeMapPanel();
    await loadFieldMap();
    announceStatus(`Deleted ${p.name}`);
  } catch (err) {
    alert(err.message);
  }
}

// ========================================
// ADD AND EDIT A SITE
// ========================================
function openSiteForm(siteId) {
  const f = siteId !== null ? (mapState.data.sites || []).find(x => x.id === siteId) : null;
  mapState.editingSite = f ? f.id : null;
  mapState.formOpen = false;
  mapState.siteFormOpen = true;
  mapState.selectedId = null;
  if (mapState.draftLayer) mapState.draftLayer.clearLayers();
  document.getElementById("mapPanel").hidden = false;
  document.getElementById("plotDetails").hidden = true;
  document.getElementById("plotForm").hidden = true;
  document.getElementById("siteForm").hidden = false;
  setVal("sfTitle", f ? `Edit ${f.name}` : "Add site");
  document.getElementById("sfName").value = f ? f.name : "";
  document.getElementById("sfPath").value = f
    ? (f.path || []).map(c => `${c[0]}, ${c[1]}`).join("\n") : "";

  document.getElementById("sfDelete").hidden = !f;
  showSiteError("");
  document.getElementById("sfName").focus();
}

function showSiteError(msg) {
  const box = document.getElementById("sfError");
  box.textContent = msg || "";
  box.style.display = msg ? "block" : "none";
}

async function saveSiteForm() {
  const path = document.getElementById("sfPath").value
    .split("\n").map(line => line.trim()).filter(Boolean)
    .map(line => line.split(",").map(v => parseFloat(v)));
  if (path.some(c => c.length !== 2 || !c.every(Number.isFinite))) {
    showSiteError("Write each path point as: latitude, longitude");
    return;
  }
  const body = { name: document.getElementById("sfName").value, path: path };
  const id = mapState.editingSite;
  try {
    const data = await stdFetch(id === null ? "/api/sites" : `/api/sites/${id}`,
                                jsonBody(id === null ? "POST" : "PUT", body));
    closeMapPanel();

    mapState.siteId = data.site.id;
    mapState.fitted = false;
    await loadFieldMap();
    announceStatus(`Saved ${data.site.name}`);
  } catch (err) {
    showSiteError(err.message);
  }
}

async function deleteCurrentSite() {
  const f = (mapState.data.sites || []).find(x => x.id === mapState.editingSite);
  if (!f || !confirm(`Delete ${f.name}?`)) return;
  try {
    await stdFetch(`/api/sites/${f.id}`, { method: "DELETE" });
    closeMapPanel();
    mapState.siteId = null;
    mapState.fitted = false;
    await loadFieldMap();
    announceStatus(`Deleted ${f.name}`);
  } catch (err) {
    showSiteError(err.message);
  }
}
