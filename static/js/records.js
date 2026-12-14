// ========================================
// RECORD LIST
// ========================================
const recState = { plots: [], varieties: [], byId: {} };

async function loadRecords() {
  const month = document.getElementById("recMonthFilter").value;
  const plot = document.getElementById("recPlotFilter").value;
  const variant = document.getElementById("recVariantFilter").value;
  const status = document.getElementById("recStatusFilter").value;

  const qs = new URLSearchParams({ month, plot, variant, status });
  const res = await fetch("/api/records?" + qs.toString());
  const data = await res.json();
  recState.plots = data.plot_choices || [];
  recState.varieties = data.variety_choices || [];
  if (!recState.varieties.length) {

    try {
      const v = await stdFetch("/api/varieties");
      recState.varieties = (v.varieties || []).map(x => ({ id: x.id, name: x.name }));
    } catch (e) {  }
  }

  populateFilter("recMonthFilter", data.filters.months, "All months");
  populateFilter("recPlotFilter", data.filters.plots, "All plots");
  populateFilter("recVariantFilter", data.filters.variants, "All varieties");
  populateFilter("recStatusFilter", data.filters.statuses, "All statuses");

  const container = document.getElementById("recordsList");
  container.innerHTML = "";
  if (!data.records.length) {
    container.innerHTML = `<div style="text-align:center; padding:28px; color:var(--muted);">No records match the current filters.</div>`;
    return;
  }

  recState.byId = {};
  data.records.forEach(r => {
    const imgUrl = `/api/records/${encodeURIComponent(r.id)}/image`;
    const item = document.createElement("div");
    item.className = "rec-item";
    item.dataset.id = r.id;
    const isHealthy = r.status === "Healthy";
    const chipClass = isHealthy ? "green" : "red";
    const chipText = isHealthy ? "Healthy" : "Inspect";
    const labStr = r.lab_l != null ? `${r.lab_l.toFixed(1)} / ${r.lab_a.toFixed(1)} / ${r.lab_b.toFixed(1)}` : "—";


    const heightMeasured = r.height_measured !== false;
    const heightShort = heightMeasured ? `${r.avg_height.toFixed(1)} cm` : "Not measured";
    const spread = heightMeasured && r.min_height != null && r.max_height != null
      ? ` (${r.min_height.toFixed(1)}–${r.max_height.toFixed(1)})` : "";
    const heightFull = heightMeasured
      ? `${r.avg_height.toFixed(1)} cm${spread} · ${r.height_report}`
      : "Not measured";

    item.innerHTML = `
      <div class="rec-summary" onclick="this.parentElement.classList.toggle('expanded')">
        <div style="font-weight:700;">${r.id}</div>
        <div style="color:var(--muted);">${r.captured_short}</div>
        <div>${r.plot}</div>
        <div${heightMeasured ? "" : ' style="color:var(--muted);"'}>${heightShort}</div>
        <div style="font-weight:700;">${Math.round(r.avg_hue)}</div>
        <div><span class="chip ${chipClass}">${chipText}</span></div>
      </div>
      <div class="rec-detail">
        <img class="rec-thumb" src="/api/records/${encodeURIComponent(r.id)}/image" alt="${r.id}" onerror="this.style.display='none'" />
        <div style="flex:1; display:flex; flex-direction:column; gap:6px;">
          <div class="kv-row"><span class="kv-label">Captured</span><span class="kv-val">${r.captured_full}</span></div>
          <div class="kv-row"><span class="kv-label">Plot</span><span class="kv-val">${r.plot}</span></div>
          <div class="kv-row"><span class="kv-label">Variety</span><span class="kv-val">${r.variant}</span></div>
          <div class="kv-row"><span class="kv-label">GPS</span><span class="kv-val"${r.gps ? "" : ' style="color:var(--muted);"'}>${r.gps || "No fix"}</span></div>
        </div>
        <div style="flex:1; display:flex; flex-direction:column; gap:6px;">
          <div class="kv-row"><span class="kv-label">Median hue</span><span class="kv-val">${r.avg_hue.toFixed(1)} · ${r.leaf_report}</span></div>
          <div class="kv-row"><span class="kv-label">CIELAB (L*/a*/b*)</span><span class="kv-val">${labStr}</span></div>
          <div class="kv-row"><span class="kv-label">Height (avg, min–max)</span><span class="kv-val">${heightFull}</span></div>
          <div class="kv-row"><span class="kv-label">Health Index</span><span class="kv-val">${r.health_index != null ? r.health_index.toFixed(0) + "%" : "—"}</span></div>
          <div class="kv-row"><span class="kv-label">Status</span><span class="kv-val" style="color:${isHealthy ? 'var(--good)' : 'var(--red-text)'};">${r.status}</span></div>
        </div>
        <div class="rec-actions">
          ${r.file_path ? `<a class="btn small" target="_blank" href="${imgUrl}?kind=full">Full image</a>` : ""}
          ${r.seg_path ? `<a class="btn small" target="_blank" href="${imgUrl}?kind=segmented">Segmented</a>` : ""}
          ${r.file_path ? `<a class="btn small" href="${imgUrl}?kind=full&download=true">Download</a>` : ""}
          <span class="grow"></span>
          <button type="button" class="btn small" onclick="openRecordEdit('${r.id}')">Edit</button>
          <button type="button" class="btn small" onclick="deleteRecord('${r.id}')">Delete</button>
        </div>
        ${r.file_path ? `<div class="rec-path">Saved as ${escapeHtml(r.file_path)}${r.seg_path ? " and " + escapeHtml(r.seg_path) : ""}</div>` : ""}
        <div class="rec-edit" id="recEdit-${r.id}" hidden></div>
      </div>
    `;
    recState.byId[r.id] = r;
    container.appendChild(item);
  });
}

function populateFilter(selectId, items, allLabel) {
  const sel = document.getElementById(selectId);
  const current = sel.value || "All";
  sel.innerHTML = `<option value="All">${allLabel}</option>`;
  (items || []).forEach(v => {
    const opt = document.createElement("option");
    opt.value = v;
    opt.textContent = v;
    if (v === current) opt.selected = true;
    sel.appendChild(opt);
  });
}

function expandRecordById(recId) {
  document.querySelectorAll(".rec-item").forEach(el => {
    if (el.dataset.id === recId) {
      el.classList.add("expanded");
      el.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  });
}

// ========================================
// EDIT A RECORD
// ========================================
function openRecordEdit(recId) {
  const r = recState.byId[recId];
  const box = document.getElementById("recEdit-" + recId);
  if (!r || !box) return;
  if (!box.hidden) { box.hidden = true; return; }
  const plotOpts = [`<option value="auto">Auto (nearest to GPS)</option>`]
    .concat(recState.plots.map(p => `<option value="${p.id}">${escapeHtml(p.name)}</option>`))
    .concat([`<option value="none">No plot</option>`]).join("");
  const varOpts = recState.varieties.length
    ? recState.varieties.map(v => `<option value="${v.id}">${escapeHtml(v.name)}</option>`).join("")
    : `<option value="">No varieties: add one in Standards</option>`;
  box.innerHTML = `
    <label>Plot<select id="rePlot-${recId}" onchange="onRecordPlotChange('${recId}')">${plotOpts}</select></label>
    <label>Variety<select id="reVariety-${recId}">${varOpts}</select></label>
    <label>GPS (lat, lon)<input type="text" id="reGps-${recId}" placeholder="No fix" /></label>
    <label>Avg height (cm)<input type="number" id="reHeight-${recId}" min="1" max="300" step="0.1" placeholder="Not measured" /></label>
    <div class="survey-error" id="reError-${recId}" style="display:none;" role="alert"></div>
    <div class="rec-actions">
      <span class="grow"></span>
      <button type="button" class="btn small" onclick="document.getElementById('recEdit-${recId}').hidden = true">Cancel</button>
      <button type="button" class="btn primary small" onclick="saveRecordEdit('${recId}')">Save</button>
    </div>`;
  document.getElementById("rePlot-" + recId).value =
    r.plot_id !== null ? String(r.plot_id) : "auto";
  if (r.variety_id !== null) document.getElementById("reVariety-" + recId).value = String(r.variety_id);
  document.getElementById("reGps-" + recId).value = r.gps || "";
  document.getElementById("reHeight-" + recId).value = r.height_measured ? r.avg_height.toFixed(1) : "";
  box.hidden = false;
}

function onRecordPlotChange(recId) {
  const val = document.getElementById("rePlot-" + recId).value;
  const p = recState.plots.find(x => String(x.id) === val);
  if (p && p.variety_id !== null) document.getElementById("reVariety-" + recId).value = String(p.variety_id);
}

async function saveRecordEdit(recId) {
  const err = document.getElementById("reError-" + recId);
  const body = {
    plot: document.getElementById("rePlot-" + recId).value,
    variety_id: parseInt(document.getElementById("reVariety-" + recId).value, 10),
    gps: document.getElementById("reGps-" + recId).value,
  };
  const h = document.getElementById("reHeight-" + recId).value.trim();
  body.height_cm = h === "" ? null : parseFloat(h);
  if (h !== "" && !(body.height_cm >= 1 && body.height_cm <= 300)) {
    err.textContent = "Height must be between 1 and 300 cm, or blank for not measured.";
    err.style.display = "block";
    return;
  }
  try {
    await stdFetch(`/api/records/${encodeURIComponent(recId)}`, jsonBody("PUT", body));
    await loadRecords();
    expandRecordById(recId);
    announceStatus(`Saved ${recId}`);
  } catch (e) {
    err.textContent = e.message;
    err.style.display = "block";
  }
}

// ========================================
// DELETE A RECORD
// ========================================
async function deleteRecord(recId) {
  if (!confirm(`Delete ${recId}? Its image files and validation readings are deleted too. This cannot be undone.`)) return;
  try {
    await stdFetch(`/api/records/${encodeURIComponent(recId)}`, { method: "DELETE" });
    await loadRecords();
    announceStatus(`Deleted ${recId}`);
  } catch (e) {
    alert(e.message);
  }
}
