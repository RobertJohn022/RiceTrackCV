// ========================================
// VALIDATION TABLE
// ========================================
const valState = { rows: {}, editId: null, panels: [] };

async function loadValidation() {
  const res = await fetch("/api/validation");
  const data = await res.json();
  const m = data.metrics;
  valState.panels = data.panels || [];

  const chip = document.getElementById("valSummaryChip");
  chip.textContent = m.panel_matched != null && m.n_panel
    ? `${m.n} paired samples · ${m.panel_matched} of ${m.n_panel} panels matched`
    : `${m.n} paired samples`;
  chip.className = "chip " + (m.n > 0 ? "green" : "gray");

  document.getElementById("valHeightMae").textContent = m.height_mae != null ? `${m.height_mae.toFixed(2)} cm` : "—";
  document.getElementById("valHeightRmse").textContent = m.height_rmse != null ? `${m.height_rmse.toFixed(2)} cm` : "—";
  document.getElementById("valPanelMae").textContent =
    m.panel_mae != null ? `${m.panel_mae.toFixed(2)}` : "—";
  document.getElementById("valPanelAgree").textContent =
    m.panel_agreement != null ? `${m.panel_agreement.toFixed(0)}%` : "—";

  const tbody = document.getElementById("valTableBody");
  tbody.innerHTML = "";
  if (!data.rows.length) {
    tbody.innerHTML = `<tr><td colspan="9" style="text-align:center; color:var(--muted); padding:24px;">No validation pairs yet. Add a manual reading to begin testing.</td></tr>`;
    return;
  }

  valState.rows = {};
  data.rows.forEach(r => {
    const tr = document.createElement("tr");

    const cvMeasured = r.cv_height_report !== "not measured";
    const hErrCol = cvMeasured && r.height_error > 2.0 ? "var(--red-text)" : "var(--text)";

    const hasPanel = r.panel_error !== null;
    const pErrCol = hasPanel && r.panel_error > 0 ? "var(--red-text)" : "var(--text)";
    const stCol = r.status === "Test - Healthy" ? "var(--good)" : "var(--red-text)";
    tr.innerHTML = `
      <td style="font-weight:700;">${r.record_id}</td>
      <td${cvMeasured ? "" : ' style="color:var(--muted);"'}>${cvMeasured ? r.cv_height.toFixed(1) + " cm" : "Not measured"}</td>
      <td>${r.manual_height.toFixed(1)} cm</td>
      <td style="font-weight:700; color:${hErrCol};">${cvMeasured ? r.height_error.toFixed(1) : "—"}</td>
      <td${hasPanel ? "" : ' style="color:var(--muted);"'}>${r.cv_panel !== null ? "Panel " + r.cv_panel : "Out of range"} <span style="color:var(--muted);">· hue ${r.cv_hue.toFixed(1)}</span></td>
      <td>Panel ${r.manual_panel}</td>
      <td style="font-weight:700; color:${pErrCol};">${hasPanel ? r.panel_error : "—"}</td>
      <td style="font-weight:700; color:${stCol};">${r.status}</td>
      <td class="val-actions">
        <button type="button" class="btn small" onclick="openValidationModal(${r.validation_id})">Edit</button>
        <button type="button" class="btn small" onclick="deleteValidation(${r.validation_id})">Delete</button>
      </td>
    `;
    valState.rows[r.validation_id] = r;
    tbody.appendChild(tr);
  });
}

// ========================================
// LCC PANEL PICKER
// ========================================
function fillPanelPicker(selected) {
  const sel = document.getElementById("modalManualPanel");
  if (!sel) return;
  const panels = valState.panels.length ? valState.panels
    : [{ n: 2, tone: "yellowish" }, { n: 3, tone: "yellow green" },
       { n: 4, tone: "healthy green" }, { n: 5, tone: "dark green" }];
  sel.innerHTML = "";
  panels.forEach(p => {
    const opt = document.createElement("option");
    opt.value = String(p.n);
    opt.textContent = `Panel ${p.n} · ${p.tone}`;
    sel.appendChild(opt);
  });
  sel.value = String(selected);
}

// ========================================
// ADD AND EDIT A READING
// ========================================
async function openValidationModal(validationId) {
  const editing = validationId !== undefined && valState.rows[validationId];
  valState.editId = editing ? validationId : null;
  const sel = document.getElementById("modalRecordSelect");
  sel.innerHTML = "";
  if (editing) {
    const r = valState.rows[validationId];
    sel.innerHTML = `<option value="${escapeHtml(r.record_id)}">${escapeHtml(r.record_id)} · ${escapeHtml(r.plot)}</option>`;
    sel.disabled = true;
    document.getElementById("modalManualHeight").value = r.manual_height;
    fillPanelPicker(r.manual_panel);
    document.getElementById("modalNotes").value = r.notes || "";
  } else {
    const res = await fetch("/api/records");
    const data = await res.json();
    data.records.forEach(r => {
      const opt = document.createElement("option");
      opt.value = r.id;
      opt.textContent = `${r.id} · ${r.plot} · median hue ${r.avg_hue.toFixed(1)}`;
      sel.appendChild(opt);
    });
    sel.disabled = false;


    const dh = (state.standards && state.standards.height) || [98, 101];
    document.getElementById("modalManualHeight").value = ((dh[0] + dh[1]) / 2).toFixed(1);
    fillPanelPicker(4);
    document.getElementById("modalNotes").value = "";
  }
  document.getElementById("valModalTitle").textContent =
    editing ? "Edit manual reading" : "Add manual reading";
  document.getElementById("valModalSave").textContent = "Save";
  document.getElementById("valModal").classList.add("show");
}

function closeValidationModal() {
  document.getElementById("valModal").classList.remove("show");
}

async function submitValidationReading() {
  const payload = {
    record_id: document.getElementById("modalRecordSelect").value,
    manual_height: parseFloat(document.getElementById("modalManualHeight").value),
    manual_panel: parseInt(document.getElementById("modalManualPanel").value, 10),
    notes: document.getElementById("modalNotes").value
  };
  const editing = valState.editId !== null;
  const res = await fetch(editing ? `/api/validation/${valState.editId}` : "/api/validation", {
    method: editing ? "PUT" : "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload)
  });
  const data = await res.json();
  if (data.error) {
    alert(data.error);
    return;
  }
  closeValidationModal();
  loadValidation();
}

// ========================================
// DELETE A READING
// ========================================
async function deleteValidation(validationId) {
  const r = valState.rows[validationId];
  if (!r || !confirm(`Delete the manual reading for ${r.record_id}? This cannot be undone.`)) return;
  try {
    await stdFetch(`/api/validation/${validationId}`, { method: "DELETE" });
    loadValidation();
    announceStatus("Validation reading deleted");
  } catch (e) {
    alert(e.message);
  }
}
