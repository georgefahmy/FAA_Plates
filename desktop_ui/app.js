/**
 * FAA Approach Plate 4-Color Tactical Enhancer
 * Dual-Mode Client Logic (desktop_ui/app.js) — supports macOS PyWebView & FastAPI Web UI
 */

let currentPlatePath = null;
let currentUploadId = null;
let currentUploadName = null;
let currentChart = null;
let currentChartsList = [];
let currentPlateData = null;
let zoomLevel = 1.0;
let currentViewMode = "original";
let searchDebounceTimer = null;
let dynonFormat = "png";
let dynonMode = "enhanced";
let dynonNavList = [];
let isPipelinePaused = false;
let isPipelineRunning = false;
let isWebMode = false;
let isAdminUser = true;
let installedEditions = [];
let installedDucNames = new Set();
let availableEditionsList = [];
let serverChartdataWorkers = 2;
let appBootstrapped = false;
let pipelinePollTimer = null;

// Wait for PyWebView Native Bridge (macOS Desktop Mode)
window.addEventListener("pywebviewready", async () => {
  appBootstrapped = true;
  isWebMode = false;
  try {
    const initData = await window.pywebview.api.init_app();
    onAppInitialized(initData);
  } catch (err) {
    console.error("Failed to initialize desktop API:", err);
  }
});

// Fallback / Immediate Bootstrap for HTTP Web Mode
window.addEventListener("DOMContentLoaded", () => {
  initUploadAndDragDrop();
  if (window.location.protocol === "http:" || window.location.protocol === "https:") {
    if (!window.pywebview) {
      bootstrapWebMode();
    }
  } else {
    setTimeout(() => {
      if (!appBootstrapped && !window.pywebview) {
        bootstrapWebMode();
      }
    }, 200);
  }
});

async function bootstrapWebMode() {
  if (appBootstrapped) return;
  appBootstrapped = true;
  isWebMode = true;
  document.body.classList.add("web-mode");

  // Enable web-only UI controls & hide native folder picker buttons
  document.querySelectorAll(".browse-folder-btn").forEach(btn => btn.classList.add("hidden"));
  const genHeading = document.getElementById("dynon-gen-heading");
  if (genHeading) genHeading.textContent = "⚡ 2. Dynon Avionics SkyView Package Generator";
  const customInput = document.getElementById("custom-edition-input");
  if (customInput) customInput.addEventListener("input", updateDynamicActionControls);
  const uploadBtn = document.getElementById("btn-upload-plate");
  if (uploadBtn) uploadBtn.classList.remove("hidden");
  const artifactsCard = document.getElementById("web-artifacts-card");
  if (artifactsCard) artifactsCard.classList.remove("hidden");

  try {
    const resp = await fetch("/api/init");
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const initData = await resp.json();
    onAppInitialized(initData);
  } catch (err) {
    console.error("Failed to initialize Web API:", err);
  }
}

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function formatBytes(bytes) {
  const b = Number(bytes) || 0;
  if (b < 1024) return `${b} B`;
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KB`;
  if (b < 1024 * 1024 * 1024) return `${(b / (1024 * 1024)).toFixed(1)} MB`;
  return `${(b / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

function updateEmptyCatalogState(isAvailable) {
  const emptyEl = document.getElementById("empty-catalog-state");
  const singleContainer = document.getElementById("single-canvas-container");
  if (!emptyEl) return;

  if (!isAvailable && !currentPlatePath && !currentUploadId) {
    emptyEl.classList.remove("hidden");
    if (singleContainer) singleContainer.classList.add("hidden");
  } else {
    emptyEl.classList.add("hidden");
  }
}

function refreshServerOptionBadges() {
  const cycleSelect = document.getElementById("dynon-cycle-select");
  if (cycleSelect && availableEditionsList.length > 0) {
    const prevVal = cycleSelect.value;
    cycleSelect.innerHTML = "";
    availableEditionsList.forEach((ed, idx) => {
      const opt = document.createElement("option");
      opt.value = ed.edition;
      const onServer = installedEditions.includes(ed.edition);
      opt.textContent = onServer ? `${ed.label} ✓ On Server` : ed.label;
      if (prevVal ? ed.edition === prevVal : idx === 0) opt.selected = true;
      cycleSelect.appendChild(opt);
    });
    const customOpt = document.createElement("option");
    customOpt.value = "custom";
    customOpt.textContent = "Custom Edition Code...";
    if (prevVal === "custom") customOpt.selected = true;
    cycleSelect.appendChild(customOpt);
  }

  const navSelect = document.getElementById("dynon-nav-select");
  if (navSelect && dynonNavList.length > 0) {
    const prevNav = navSelect.value;
    navSelect.innerHTML = "";
    dynonNavList.forEach((db, idx) => {
      const opt = document.createElement("option");
      opt.value = db.url;
      const onServer = installedDucNames.has(db.filename);
      opt.textContent = onServer ? `${db.label} ✓ On Server` : db.label;
      if (prevNav ? db.url === prevNav : idx === 0) opt.selected = true;
      navSelect.appendChild(opt);
    });
  }
}

function getSelectedEdition() {
  const cycleSelect = document.getElementById("dynon-cycle-select");
  if (!cycleSelect) return "";
  if (cycleSelect.value === "custom") {
    return (document.getElementById("custom-edition-input")?.value || "").trim();
  }
  return (cycleSelect.value || "").trim();
}

function updateDynamicActionControls() {
  if (!isWebMode) return;

  const ed = getSelectedEdition();
  const onServer = Boolean(ed && installedEditions.includes(ed));
  const hasAnyCatalog = installedEditions.length > 0;
  const lockControls = !isAdminUser || isPipelineRunning;

  const btnDl = document.getElementById("btn-run-dl");
  const statusBadge = document.getElementById("cycle-server-status");
  if (btnDl && statusBadge) {
    if (onServer) {
      btnDl.classList.add("hidden");
      statusBadge.textContent = `✅ Cycle ${ed} is already on the server — ready to browse or generate ChartData`;
      statusBadge.classList.remove("hidden");
    } else {
      statusBadge.classList.add("hidden");
      btnDl.classList.remove("hidden");
      btnDl.textContent = ed ? `📥 Download Cycle ${ed} to Server` : "📥 Download FAA d-TPP Data";
      btnDl.disabled = lockControls;
    }
  }

  const btnAll = document.getElementById("btn-run-all");
  const btnGen = document.getElementById("btn-run-gen");
  if (btnAll && btnGen) {
    if (onServer) {
      btnAll.classList.add("hidden");
      btnGen.classList.remove("hidden");
      btnGen.className = "btn btn-primary btn-lg";
      btnGen.textContent = `⚡ Generate Dynon ChartData (Cycle ${ed})`;
      btnGen.disabled = lockControls;
    } else {
      btnAll.classList.remove("hidden");
      btnAll.className = "btn btn-primary btn-lg";
      btnAll.textContent = ed
        ? `🚀 Download Cycle ${ed} & Generate Dynon Plates`
        : "🚀 Download FAA Data & Generate Dynon Plates";
      btnAll.disabled = lockControls;

      if (hasAnyCatalog) {
        btnGen.classList.remove("hidden");
        btnGen.className = "btn btn-secondary";
        btnGen.textContent = `⚡ Generate from Current Server Cycle (${installedEditions[0]})`;
        btnGen.disabled = lockControls;
      } else {
        btnGen.classList.add("hidden");
      }
    }
  }

  const workerHint = document.getElementById("gen-worker-hint");
  if (workerHint) {
    workerHint.textContent = `Runs in background • max ${serverChartdataWorkers} CPU cores (low priority)`;
    workerHint.classList.remove("hidden");
  }
}

function applyAdminControlState() {
  const banner = document.getElementById("admin-readonly-banner");
  const disabled = isWebMode && !isAdminUser;
  if (banner) {
    banner.classList.toggle("hidden", !disabled);
  }
  if (disabled) {
    setPipelineActionButtonsEnabled(false);
    const btnNav = document.getElementById("btn-download-nav-only");
    if (btnNav) btnNav.disabled = true;
  }
  updateDynamicActionControls();
}

function onAppInitialized(data) {
  if (data.mode === "web") {
    isWebMode = true;
    document.body.classList.add("web-mode");
    const genHeading = document.getElementById("dynon-gen-heading");
    if (genHeading) genHeading.textContent = "⚡ 2. Dynon Avionics SkyView Package Generator";
  }

  if (data.chartdata_workers) {
    serverChartdataWorkers = Number(data.chartdata_workers) || 2;
  }
  installedEditions = data.installed_editions || [];
  installedDucNames = new Set(
    ((data.artifacts && data.artifacts.duc_files) || []).map(d => d.name)
  );
  isAdminUser = data.is_admin !== false;

  // Update cycle badge
  const cycleBadge = document.getElementById("cycle-badge");
  if (data.cycle) {
    cycleBadge.textContent = `Cycle ${data.cycle}`;
    cycleBadge.title = `Valid: ${data.from_edate} to ${data.to_edate}`;
  } else {
    cycleBadge.textContent = "No Cycle";
  }

  // Set default directory paths in Dynon tab
  const faaInput = document.getElementById("path-faa-dir");
  const outInput = document.getElementById("path-out-dir");
  const navInput = document.getElementById("path-nav-dir");
  if (faaInput) { faaInput.value = data.faa_dir || ""; faaInput.title = data.faa_dir || ""; }
  if (outInput) { outInput.value = data.output_dir || ""; outInput.title = data.output_dir || ""; }
  if (navInput) { navInput.value = data.dynon_nav_dir || ""; navInput.title = data.dynon_nav_dir || ""; }

  // Populate FAA Editions & Dynon Nav (.duc) dropdowns with server badges
  availableEditionsList = data.available_editions || [];
  dynonNavList = data.dynon_databases || [];
  refreshServerOptionBadges();

  // Set default airport & charts if available
  if (data.default_airport && data.default_charts && data.default_charts.length > 0) {
    document.getElementById("airport-search-input").value = data.default_airport.ident;
    setViewMode("original");
    populatePlateSelect(data.default_charts);
    updateEmptyCatalogState(true);
  } else {
    updateEmptyCatalogState(Boolean(data.is_catalog_available));
  }

  if (isWebMode) {
    applyAdminControlState();
    if (data.artifacts) {
      renderWebArtifacts(data.artifacts);
    }
    if (data.pipeline && data.pipeline.running) {
      showRunningProgressCard(data.pipeline);
      startPipelinePolling();
    }
  }
}

// ==========================================================================
// Tabs & Views
// ==========================================================================
function switchTab(tabName) {
  document.querySelectorAll(".tab-btn").forEach(btn => btn.classList.remove("active"));
  document.querySelectorAll(".app-view").forEach(view => view.classList.remove("active"));

  if (tabName === "viewer") {
    document.getElementById("tab-btn-viewer").classList.add("active");
    document.getElementById("view-viewer").classList.add("active");
  } else {
    document.getElementById("tab-btn-dynon").classList.add("active");
    document.getElementById("view-dynon").classList.add("active");
  }
}

// ==========================================================================
// Airport Search & Autocomplete
// ==========================================================================
const searchInput = document.getElementById("airport-search-input");
const resultsDropdown = document.getElementById("airport-results");

searchInput.addEventListener("input", (e) => {
  clearTimeout(searchDebounceTimer);
  const q = e.target.value.trim();
  if (q.length < 2) {
    resultsDropdown.classList.add("hidden");
    return;
  }

  searchDebounceTimer = setTimeout(async () => {
    try {
      let matches = [];
      if (isWebMode) {
        const resp = await fetch(`/api/airports?q=${encodeURIComponent(q)}&limit=15`);
        if (resp.ok) matches = await resp.json();
      } else {
        matches = await window.pywebview.api.search_airports(q);
      }
      renderSearchResults(matches);
    } catch (err) {
      console.error("Airport search failed:", err);
    }
  }, 200);
});

function renderSearchResults(airports) {
  resultsDropdown.innerHTML = "";
  if (!airports || airports.length === 0) {
    resultsDropdown.classList.add("hidden");
    return;
  }

  airports.forEach(a => {
    const item = document.createElement("div");
    item.className = "ac-item";
    item.innerHTML = `
      <span class="ac-item-ident">${escapeHtml(a.ident)}</span>
      <span class="ac-item-name">${escapeHtml(a.city)}, ${escapeHtml(a.state)} (${a.iac_count} IAPs)</span>
    `;
    item.onclick = () => selectAirport(a);
    resultsDropdown.appendChild(item);
  });

  resultsDropdown.classList.remove("hidden");
}

document.addEventListener("click", (e) => {
  if (!searchInput.contains(e.target) && !resultsDropdown.contains(e.target)) {
    resultsDropdown.classList.add("hidden");
  }
});

async function selectAirport(airport) {
  searchInput.value = airport.ident;
  resultsDropdown.classList.add("hidden");
  currentUploadId = null;
  currentUploadName = null;
  setViewMode("original");

  try {
    let charts = [];
    if (isWebMode) {
      const resp = await fetch(`/api/airports/${encodeURIComponent(airport.id)}/charts`);
      if (resp.ok) charts = await resp.json();
    } else {
      charts = await window.pywebview.api.get_airport_charts(airport.id);
    }
    populatePlateSelect(charts);
  } catch (err) {
    console.error("Failed to load charts:", err);
  }
}

function populatePlateSelect(charts) {
  const plateSelect = document.getElementById("plate-select");
  plateSelect.innerHTML = "";
  currentChartsList = charts || [];
  currentUploadId = null;
  currentUploadName = null;

  if (!charts || charts.length === 0) {
    const opt = document.createElement("option");
    opt.textContent = "No approach plates found";
    plateSelect.appendChild(opt);
    currentPlatePath = null;
    currentChart = null;
    updateEmptyCatalogState(false);
    return;
  }

  // Separate approach plates from standard documents
  const approachCharts = charts.filter(c => c.is_approach || c.chart_code === "IAP" || c.chart_code === "IAC");
  const otherCharts = charts.filter(c => !(c.is_approach || c.chart_code === "IAP" || c.chart_code === "IAC"));

  if (approachCharts.length > 0) {
    const grp = document.createElement("optgroup");
    grp.label = "Approach Plates (Enhanced 4-Color Briefing)";
    approachCharts.forEach(c => {
      const opt = document.createElement("option");
      opt.value = c.pdf_path;
      opt.textContent = c.label;
      grp.appendChild(opt);
    });
    plateSelect.appendChild(grp);
  }

  if (otherCharts.length > 0) {
    const grp = document.createElement("optgroup");
    grp.label = "Standard Documents (Diagrams, Minimums, SIDs, STARs)";
    otherCharts.forEach(c => {
      const opt = document.createElement("option");
      opt.value = c.pdf_path;
      opt.textContent = c.label;
      grp.appendChild(opt);
    });
    plateSelect.appendChild(grp);
  }

  // Default selection to first approach plate if present, else first chart
  const defaultChart = approachCharts.length > 0 ? approachCharts[0] : charts[0];
  plateSelect.value = defaultChart.pdf_path;
  currentPlatePath = defaultChart.pdf_path;
  currentChart = defaultChart;

  plateSelect.onchange = () => {
    currentUploadId = null;
    currentUploadName = null;
    currentPlatePath = plateSelect.value;
    currentChart = currentChartsList.find(c => c.pdf_path === currentPlatePath) || null;
    renderCurrentPlate();
  };

  renderCurrentPlate();
}

function navigatePlate(delta) {
  const plateSelect = document.getElementById("plate-select");
  if (!plateSelect) return;

  const validOptions = Array.from(plateSelect.options).filter(opt => opt.value);
  if (validOptions.length <= 1) return;

  let currentIndex = validOptions.findIndex(opt => opt.value === currentPlatePath);
  if (currentIndex === -1) currentIndex = 0;

  let nextIndex = currentIndex + delta;
  if (nextIndex < 0) {
    nextIndex = validOptions.length - 1;
  } else if (nextIndex >= validOptions.length) {
    nextIndex = 0;
  }

  const nextOpt = validOptions[nextIndex];
  if (nextOpt && nextOpt.value !== currentPlatePath) {
    currentUploadId = null;
    currentUploadName = null;
    plateSelect.value = nextOpt.value;
    currentPlatePath = nextOpt.value;
    currentChart = currentChartsList.find(c => c.pdf_path === currentPlatePath) || null;
    renderCurrentPlate();
  }
}

// Global Keyboard Navigation (Arrow Keys)
window.addEventListener("keydown", (e) => {
  const viewerTab = document.getElementById("view-viewer");
  if (!viewerTab || !viewerTab.classList.contains("active")) return;

  // Don't intercept when user is typing in an input field or textarea
  const tag = (e.target.tagName || "").toUpperCase();
  if (tag === "INPUT" || tag === "TEXTAREA" || e.target.isContentEditable) return;

  if (e.key === "ArrowRight" || e.key === "ArrowDown" || e.key === "PageDown") {
    e.preventDefault();
    navigatePlate(1);
  } else if (e.key === "ArrowLeft" || e.key === "ArrowUp" || e.key === "PageUp") {
    e.preventDefault();
    navigatePlate(-1);
  } else if (e.key === "1") {
    setViewMode("original");
  } else if (e.key === "2") {
    setViewMode("split");
  } else if (e.key === "3") {
    setViewMode("enhanced");
  }
});

// ==========================================================================
// Tactical Plate Rendering
// ==========================================================================
function getEnabledColors() {
  const colors = [];
  if (document.getElementById("color-cyan").checked) colors.push("CYAN");
  if (document.getElementById("color-magenta").checked) colors.push("MAGENTA");
  if (document.getElementById("color-amber").checked) colors.push("AMBER");
  if (document.getElementById("color-red").checked) colors.push("RED");
  return colors;
}

function onLayerToggle() {
  if (currentViewMode === "original") return;
  renderCurrentPlate();
}

function updateLayerControlState() {
  const colorToggles = document.getElementById("color-toggles");
  const typeBadge = document.getElementById("plate-type-badge");

  if (!currentPlateData) return;

  const isApproach = currentPlateData.is_approach !== false;

  if (currentViewMode === "original") {
    if (colorToggles) colorToggles.classList.add("disabled-controls");
    if (typeBadge) {
      typeBadge.textContent = "Official FAA Chart (Base)";
      typeBadge.classList.remove("hidden");
    }
  } else if (!isApproach) {
    if (colorToggles) colorToggles.classList.add("disabled-controls");
    if (typeBadge) {
      typeBadge.textContent = "Standard Document (No overlay)";
      typeBadge.classList.remove("hidden");
    }
  } else {
    if (colorToggles) colorToggles.classList.remove("disabled-controls");
    if (typeBadge) typeBadge.classList.add("hidden");
  }
}

async function renderCurrentPlate(forcedMode) {
  if (!currentPlatePath && !currentUploadId) return;

  updateEmptyCatalogState(true);
  const mode = forcedMode || currentViewMode;

  const overlay = document.getElementById("loading-overlay");
  const loadingText = overlay ? overlay.querySelector(".loading-text") : null;
  if (loadingText) {
    loadingText.textContent = (mode === "original")
      ? "Loading Official Chart..."
      : "Enhancing Approach Plate...";
  }
  if (overlay) overlay.classList.remove("hidden");

  const colors = getEnabledColors();
  const chartCode = currentChart ? currentChart.chart_code : null;

  try {
    let result;
    if (isWebMode) {
      const resp = await fetch("/api/render", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          pdf_path: currentUploadId ? null : currentPlatePath,
          upload_id: currentUploadId,
          colors,
          categories: ["A", "B"],
          approaches: ["LPV", "LNAV/VNAV"],
          opacity: 1.0,
          chart_code: chartCode,
          view_mode: mode,
        }),
      });
      result = await resp.json();
      if (!resp.ok) {
        result = { success: false, error: result.detail || `HTTP ${resp.status}` };
      }
    } else {
      result = await window.pywebview.api.render_plate(
        currentPlatePath,
        colors,
        ["A", "B"],
        ["LPV", "LNAV/VNAV"],
        1.0,
        chartCode,
        mode
      );
    }

    if (result.success) {
      currentPlateData = result;
      updateImageView();
      updateLayerControlState();

      // Update 5 A's Briefing drawer
      const briefingContent = document.getElementById("briefing-content");
      if (result.briefing) {
        briefingContent.innerHTML = formatMarkdown(result.briefing);
      }
    } else {
      console.error("Error rendering plate:", result.error);
    }
  } catch (err) {
    console.error("Render API call failed:", err);
  } finally {
    if (overlay) overlay.classList.add("hidden");
  }
}

function updateImageView() {
  if (!currentPlateData) return;

  const singleContainer = document.getElementById("single-canvas-container");
  const splitContainer = document.getElementById("split-canvas-container");
  const mainImg = document.getElementById("main-plate-img");
  const origImg = document.getElementById("split-orig-img");
  const enhImg = document.getElementById("split-enh-img");

  if (currentViewMode === "split") {
    singleContainer.classList.add("hidden");
    singleContainer.style.display = "none";
    splitContainer.classList.remove("hidden");
    splitContainer.style.display = "flex";
    if (currentPlateData.original_image) {
      origImg.src = currentPlateData.original_image;
    }
    if (currentPlateData.enhanced_image) {
      enhImg.src = currentPlateData.enhanced_image;
    }
  } else {
    splitContainer.classList.add("hidden");
    splitContainer.style.display = "none";
    singleContainer.classList.remove("hidden");
    singleContainer.style.display = "flex";
    const src = (currentViewMode === "original")
      ? currentPlateData.original_image
      : (currentPlateData.enhanced_image || currentPlateData.original_image);
    if (src) {
      mainImg.src = src;
    }
  }
  applyZoom();
}

async function setViewMode(mode) {
  currentViewMode = mode;
  document.querySelectorAll(".segmented-control .seg-btn").forEach(btn => {
    btn.classList.toggle("active", btn.id === `view-mode-${mode}`);
  });

  // If switching to enhanced or split and enhanced_image is not yet loaded, load it on demand
  if ((mode === "enhanced" || mode === "split") && (!currentPlateData || !currentPlateData.enhanced_image)) {
    await renderCurrentPlate(mode);
    return;
  }

  updateImageView();
  updateLayerControlState();
}

// Zoom & Pan
function zoomPlate(delta) {
  zoomLevel = Math.max(0.5, Math.min(3.0, zoomLevel + delta));
  applyZoom();
}

function resetPlateZoom() {
  zoomLevel = 1.0;
  applyZoom();
}

function applyZoom() {
  const single = document.getElementById("single-canvas-container");
  const split = document.getElementById("split-canvas-container");
  if (single) single.style.transform = `scale(${zoomLevel})`;
  if (split) split.style.transform = `scale(${zoomLevel})`;
}

// 5 A's Briefing Drawer Toggle
function toggleBriefingDrawer() {
  const drawer = document.getElementById("briefing-drawer");
  const arrow = document.getElementById("drawer-arrow");
  drawer.classList.toggle("collapsed");
  arrow.textContent = drawer.classList.contains("collapsed") ? "▲" : "▼";
}

function formatMarkdown(md) {
  return md
    .replace(/^### (.*$)/gim, '<h4 style="color:#00d7f5; margin: 8px 0 4px;">$1</h4>')
    .replace(/^## (.*$)/gim, '<h3 style="color:#f1f5f9; margin: 10px 0 6px;">$1</h3>')
    .replace(/^\* (.*$)/gim, '• $1<br>')
    .replace(/\*\*(.*?)\*\*/gim, '<strong>$1</strong>')
    .replace(/\n/gim, '<br>');
}

// Export Current Plate
async function exportCurrentPlate(format) {
  if (!currentPlatePath && !currentUploadId) return;
  const colors = getEnabledColors();
  const chartCode = currentChart ? currentChart.chart_code : null;
  const btn = document.getElementById(format === "png" ? "btn-save-png" : "btn-save-pdf");
  const origText = btn ? btn.innerHTML : "";

  try {
    if (isWebMode) {
      if (btn) {
        btn.disabled = true;
        btn.innerHTML = "⏳ Exporting...";
      }
      const resp = await fetch("/api/export", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          pdf_path: currentUploadId ? null : currentPlatePath,
          upload_id: currentUploadId,
          format_type: format,
          colors,
          categories: ["A", "B"],
          approaches: ["LPV", "LNAV/VNAV"],
          opacity: 1.0,
          chart_code: chartCode,
        }),
      });
      if (!resp.ok) {
        const errText = await resp.text();
        throw new Error(errText || `Export failed (${resp.status})`);
      }
      const blob = await resp.blob();
      const cd = resp.headers.get("Content-Disposition") || "";
      const match = cd.match(/filename="([^"]+)"/);
      const dlName = match ? match[1] : `enhanced_plate.${format}`;
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = dlName;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 5000);
      if (btn) {
        btn.innerHTML = "✅ Saved";
        setTimeout(() => { btn.innerHTML = origText; }, 2000);
      }
      return;
    }

    const res = await window.pywebview.api.save_plate_file(
      currentPlatePath,
      format,
      colors,
      ["A", "B"],
      ["LPV", "LNAV/VNAV"],
      1.0,
      chartCode
    );
    if (res.success && btn) {
      btn.innerHTML = "✅ Saved";
      setTimeout(() => { btn.innerHTML = origText; }, 2000);
    }
  } catch (err) {
    console.error("Export failed:", err);
    if (btn) btn.innerHTML = origText;
  } finally {
    if (btn) btn.disabled = false;
  }
}

// ==========================================================================
// Web Mode Custom Plate Upload (File Picker + Drag & Drop)
// ==========================================================================
function triggerUploadDialog() {
  const input = document.getElementById("plate-upload-input");
  if (input) {
    input.value = "";
    input.click();
  }
}

function initUploadAndDragDrop() {
  const input = document.getElementById("plate-upload-input");
  if (input) {
    input.addEventListener("change", (e) => {
      const file = e.target.files && e.target.files[0];
      if (file) uploadCustomPlate(file);
    });
  }

  const viewport = document.getElementById("chart-viewport");
  if (viewport) {
    viewport.addEventListener("dragover", (e) => {
      if (!isWebMode) return;
      e.preventDefault();
      viewport.classList.add("drag-over");
    });
    viewport.addEventListener("dragleave", () => {
      viewport.classList.remove("drag-over");
    });
    viewport.addEventListener("drop", (e) => {
      if (!isWebMode) return;
      e.preventDefault();
      viewport.classList.remove("drag-over");
      const file = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
      if (file) uploadCustomPlate(file);
    });
  }
}

async function uploadCustomPlate(file) {
  if (!isWebMode) return;
  const overlay = document.getElementById("loading-overlay");
  const loadingText = overlay ? overlay.querySelector(".loading-text") : null;
  if (loadingText) loadingText.textContent = `Enhancing ${file.name}...`;
  if (overlay) overlay.classList.remove("hidden");

  const form = new FormData();
  form.append("file", file);
  form.append("view_mode", "enhanced");
  form.append("colors", getEnabledColors().join(","));

  try {
    const resp = await fetch("/api/upload", { method: "POST", body: form });
    const result = await resp.json();
    if (!resp.ok || !result.success) {
      throw new Error(result.detail || result.error || `Upload failed (${resp.status})`);
    }
    currentPlatePath = null;
    currentUploadId = result.upload_id;
    currentUploadName = result.filename;
    currentChart = { chart_code: "IAP", chart_name: result.filename, is_approach: true };
    currentPlateData = result;
    currentViewMode = "enhanced";
    document.querySelectorAll(".segmented-control .seg-btn").forEach(btn => {
      btn.classList.toggle("active", btn.id === "view-mode-enhanced");
    });
    updateEmptyCatalogState(true);
    updateImageView();
    updateLayerControlState();
    const briefingContent = document.getElementById("briefing-content");
    if (briefingContent && result.briefing) {
      briefingContent.innerHTML = formatMarkdown(result.briefing);
    }
  } catch (err) {
    console.error("Plate upload failed:", err);
    alert(`Upload failed: ${err.message || err}`);
  } finally {
    if (overlay) overlay.classList.add("hidden");
  }
}

// ==========================================================================
// VIEW 2: Dynon Export & Updates
// ==========================================================================
function onCycleSelectChange() {
  const select = document.getElementById("dynon-cycle-select");
  const customGroup = document.getElementById("custom-edition-group");
  if (select.value === "custom") {
    customGroup.style.display = "block";
  } else {
    customGroup.style.display = "none";
  }
  updateDynamicActionControls();
}

function setDynonFormat(fmt) {
  dynonFormat = fmt;
  document.getElementById("fmt-png").classList.toggle("active", fmt === "png");
  document.getElementById("fmt-pdf").classList.toggle("active", fmt === "pdf");
}

function setDynonMode(mode) {
  dynonMode = mode;
  document.getElementById("mode-enhanced").classList.toggle("active", mode === "enhanced");
  document.getElementById("mode-standard").classList.toggle("active", mode === "standard");
}

async function browseFolder(type) {
  let inputId = "path-out-dir";
  if (type === "faa") inputId = "path-faa-dir";
  else if (type === "nav") inputId = "path-nav-dir";
  const input = document.getElementById(inputId);
  try {
    const res = await window.pywebview.api.select_directory(input.value);
    if (!res.cancelled && res.path) {
      input.value = res.path;
      input.title = res.path;
    }
  } catch (err) {
    console.error("Browse folder failed:", err);
  }
}

async function downloadDynonNavOnly() {
  const navSelect = document.getElementById("dynon-nav-select");
  const navUrl = navSelect.value;
  if (!navUrl) {
    return;
  }
  const matched = dynonNavList.find(db => db.url === navUrl);
  const filename = matched ? matched.filename : navUrl.split("/").pop();
  const navDir = document.getElementById("path-nav-dir").value;

  const progressCard = document.getElementById("progress-card");
  progressCard.classList.remove("hidden", "completed", "stopped", "error");
  document.getElementById("prog-status").textContent = `Downloading ${filename}...`;
  document.getElementById("prog-status").style.color = "#00d7f5";
  document.getElementById("prog-fill").style.width = "0%";
  document.getElementById("prog-eta").textContent = "Downloading";
  document.getElementById("m-stage").textContent = "NAV DOWNLOAD";
  document.getElementById("m-speed").textContent = "--";
  document.getElementById("m-vol").textContent = "--";

  const pauseBtn = document.getElementById("btn-pipeline-pause");
  const stopBtn = document.getElementById("btn-pipeline-stop");
  const doneBtn = document.getElementById("btn-pipeline-done");
  const dismissBtn = document.getElementById("btn-prog-dismiss");

  if (pauseBtn) pauseBtn.style.display = "none";
  if (stopBtn) stopBtn.style.display = "none";
  if (doneBtn) doneBtn.classList.add("hidden");
  if (dismissBtn) dismissBtn.classList.add("hidden");

  try {
    if (isWebMode) {
      const resp = await fetch("/api/dynon-nav/download", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: navUrl, filename, force: false }),
      });
      const res = await resp.json();
      if (!resp.ok) {
        throw new Error(res.detail || `HTTP ${resp.status}`);
      }
      isPipelineRunning = true;
      startPipelinePolling();
      return;
    }

    const res = await window.pywebview.api.download_dynon_nav_database(navUrl, navDir, filename);
    if (res && res.success) {
      progressCard.classList.add("completed");
      document.getElementById("prog-status").textContent = `✅ Downloaded ${filename} successfully!`;
      document.getElementById("prog-status").style.color = "#10b981";
      document.getElementById("prog-fill").style.width = "100%";
      document.getElementById("prog-eta").textContent = "Done";
      document.getElementById("m-stage").textContent = "COMPLETE";
      if (doneBtn) doneBtn.classList.remove("hidden");
      if (dismissBtn) dismissBtn.classList.remove("hidden");
    } else if (res) {
      progressCard.classList.add("error");
      document.getElementById("prog-status").textContent = `Error: ${res.error || "Download failed"}`;
      document.getElementById("prog-status").style.color = "#f53232";
      document.getElementById("prog-eta").textContent = "Failed";
      if (doneBtn) doneBtn.classList.remove("hidden");
      if (dismissBtn) dismissBtn.classList.remove("hidden");
    }
  } catch (err) {
    console.error("Nav download failed:", err);
    progressCard.classList.add("error");
    document.getElementById("prog-status").textContent = `Download failed: ${err.message || err}`;
    document.getElementById("prog-status").style.color = "#f53232";
    if (doneBtn) doneBtn.classList.remove("hidden");
    if (dismissBtn) dismissBtn.classList.remove("hidden");
  }
}

function dismissProgressCard() {
  const card = document.getElementById("progress-card");
  if (card) {
    card.classList.add("hidden");
    card.classList.remove("completed", "stopped", "error");
  }
  const pill = document.getElementById("bg-task-pill");
  if (pill && !isPipelineRunning) {
    pill.classList.add("hidden");
    pill.classList.remove("running", "done", "error");
  }
}

function setPipelineActionButtonsEnabled(enabled) {
  const btnAll = document.getElementById("btn-run-all");
  const btnDl = document.getElementById("btn-run-dl");
  const btnGen = document.getElementById("btn-run-gen");
  if (btnAll) btnAll.disabled = !enabled;
  if (btnDl) btnDl.disabled = !enabled;
  if (btnGen) btnGen.disabled = !enabled;
  updateDynamicActionControls();
}

function updateBackgroundTaskPill(p) {
  if (!isWebMode) return;
  const pill = document.getElementById("bg-task-pill");
  if (!pill || !p) return;

  if (p.stage === "complete") {
    pill.classList.remove("hidden", "running", "error");
    pill.classList.add("done");
    pill.textContent = "✅ Background Build Ready";
    return;
  }
  if (p.stage === "error" || p.is_stopped || p.stage === "stopped") {
    pill.classList.remove("hidden", "running", "done");
    pill.classList.add("error");
    pill.textContent = p.stage === "error" ? "⚠️ Task Failed" : "🛑 Task Stopped";
    return;
  }

  pill.classList.remove("hidden", "done", "error");
  pill.classList.add("running");
  const pct = Math.round((p.progress || 0) * 100);
  const stageLabel = (p.stage || "working").toUpperCase();
  pill.textContent = `⚙️ ${stageLabel} ${pct}%`;
}

async function togglePausePipeline() {
  const pauseBtn = document.getElementById("btn-pipeline-pause");
  if (!isPipelinePaused) {
    try {
      const res = isWebMode
        ? await (await fetch("/api/pipeline/pause", { method: "POST" })).json()
        : await window.pywebview.api.pause_pipeline();
      if (res.success) {
        isPipelinePaused = true;
        if (pauseBtn) pauseBtn.textContent = "▶️ Resume";
        document.getElementById("prog-status").textContent = "⏸️ [PAUSED] Pipeline paused by user";
      }
    } catch (err) {
      console.error("Pause failed:", err);
    }
  } else {
    try {
      const res = isWebMode
        ? await (await fetch("/api/pipeline/resume", { method: "POST" })).json()
        : await window.pywebview.api.resume_pipeline();
      if (res.success) {
        isPipelinePaused = false;
        if (pauseBtn) pauseBtn.textContent = "⏸️ Pause";
        document.getElementById("prog-status").textContent = "▶️ Resuming pipeline...";
      }
    } catch (err) {
      console.error("Resume failed:", err);
    }
  }
}

async function stopPipeline() {
  const stopBtn = document.getElementById("btn-pipeline-stop");
  if (stopBtn) stopBtn.disabled = true;
  document.getElementById("prog-status").textContent = "🛑 [STOPPING] Cancelling pipeline...";
  try {
    if (isWebMode) {
      await fetch("/api/pipeline/stop", { method: "POST" });
    } else {
      await window.pywebview.api.stop_pipeline();
    }
  } catch (err) {
    console.error("Stop failed:", err);
  }
}

function showRunningProgressCard(initialState) {
  const progressCard = document.getElementById("progress-card");
  progressCard.classList.remove("hidden", "completed", "stopped", "error");
  document.getElementById("prog-status").textContent = (initialState && initialState.status) || "Starting pipeline...";
  document.getElementById("prog-status").style.color = "#00d7f5";
  document.getElementById("prog-fill").style.width = `${Math.round(((initialState && initialState.progress) || 0) * 100)}%`;
  document.getElementById("prog-eta").textContent = (initialState && initialState.eta) ? `ETA: ${initialState.eta}` : "ETA: --";
  document.getElementById("m-stage").textContent = ((initialState && initialState.stage) || "STARTING").toUpperCase();
  document.getElementById("m-speed").textContent = (initialState && initialState.speed) || "--";
  document.getElementById("m-vol").textContent = (initialState && initialState.volume) || "--";

  isPipelineRunning = true;
  isPipelinePaused = Boolean(initialState && initialState.is_paused);
  setPipelineActionButtonsEnabled(false);
  updateBackgroundTaskPill(initialState || { stage: "starting", progress: 0 });

  const pauseBtn = document.getElementById("btn-pipeline-pause");
  const stopBtn = document.getElementById("btn-pipeline-stop");
  const doneBtn = document.getElementById("btn-pipeline-done");
  const dismissBtn = document.getElementById("btn-prog-dismiss");

  if (pauseBtn) {
    pauseBtn.style.display = "inline-flex";
    pauseBtn.textContent = isPipelinePaused ? "▶️ Resume" : "⏸️ Pause";
    pauseBtn.disabled = false;
  }
  if (stopBtn) {
    stopBtn.style.display = "inline-flex";
    stopBtn.disabled = false;
  }
  if (doneBtn) doneBtn.classList.add("hidden");
  if (dismissBtn) dismissBtn.classList.add("hidden");
}

async function triggerPipeline(action) {
  const cycleSelect = document.getElementById("dynon-cycle-select");
  let edition = cycleSelect.value;
  if (edition === "custom") {
    edition = document.getElementById("custom-edition-input").value.trim() || "261029";
  }

  const faaDir = document.getElementById("path-faa-dir").value;
  const outDir = document.getElementById("path-out-dir").value;

  const includeNav = document.getElementById("chk-include-nav").checked;
  const navSelect = document.getElementById("dynon-nav-select");
  const navUrl = navSelect.value;
  const matchedNav = dynonNavList.find(db => db.url === navUrl);
  const navFilename = matchedNav ? matchedNav.filename : (navUrl ? navUrl.split("/").pop() : "");
  const navDir = document.getElementById("path-nav-dir").value;

  showRunningProgressCard({ status: "Starting pipeline...", progress: 0, stage: "STARTING" });

  try {
    if (isWebMode) {
      const resp = await fetch("/api/pipeline/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          action,
          edition,
          format_type: dynonFormat,
          png_mode: dynonMode,
          dpi: 200,
          delete_zips: true,
          force: false,
          include_nav: false,
          nav_url: "",
          nav_filename: "",
        }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        throw new Error(data.detail || `HTTP ${resp.status}`);
      }
      startPipelinePolling();
      return;
    }

    await window.pywebview.api.run_pipeline(
      action,
      edition,
      faaDir,
      outDir,
      dynonFormat,
      dynonMode,
      200,
      0, // 0 = auto-detect optimal M5 Pro cores
      true,
      includeNav,
      navUrl,
      navDir,
      navFilename
    );
  } catch (err) {
    console.error("Pipeline trigger error:", err);
    window.__onPipelineProgress({ stage: "error", error: err.message || String(err) });
  }
}

function stopPipelinePolling() {
  if (pipelinePollTimer !== null) {
    clearInterval(pipelinePollTimer);
    pipelinePollTimer = null;
  }
}

function startPipelinePolling() {
  stopPipelinePolling();
  const pollOnce = async () => {
    try {
      const resp = await fetch("/api/pipeline/status");
      if (!resp.ok) return;
      const state = await resp.json();
      window.__onPipelineProgress(state);

      if (!state.running) {
        stopPipelinePolling();
        if (state.artifacts) {
          installedEditions = state.artifacts.installed_editions || installedEditions;
          installedDucNames = new Set((state.artifacts.duc_files || []).map(d => d.name));
          refreshServerOptionBadges();
          renderWebArtifacts(state.artifacts);
        }
        applyAdminControlState();
        if (state.catalog && state.catalog.is_catalog_available) {
          const cycleBadge = document.getElementById("cycle-badge");
          if (cycleBadge && state.catalog.cycle) {
            cycleBadge.textContent = `Cycle ${state.catalog.cycle}`;
          }
          if (!currentPlatePath && !currentUploadId) {
            const initResp = await fetch("/api/init");
            if (initResp.ok) {
              const refreshed = await initResp.json();
              onAppInitialized(refreshed);
            }
          }
        }
      }
    } catch (err) {
      console.error("Pipeline status poll failed:", err);
    }
  };
  pollOnce();
  pipelinePollTimer = setInterval(pollOnce, 750);
}

async function refreshWebArtifacts() {
  if (!isWebMode) return;
  try {
    const resp = await fetch("/api/artifacts");
    if (!resp.ok) return;
    const data = await resp.json();
    renderWebArtifacts(data);
  } catch (err) {
    console.error("Failed to load artifacts:", err);
  }
}

function renderWebArtifacts(artifacts) {
  const container = document.getElementById("web-artifacts-content");
  if (!container || !artifacts) return;

  const rows = [];
  const cd = artifacts.chartdata;
  if (cd && cd.available) {
    rows.push(`
      <div class="artifact-row">
        <div class="artifact-info">
          <div class="artifact-name">📦 ChartData.zip (Dynon SkyView Package)</div>
          <div class="artifact-meta">${cd.plate_count.toLocaleString()} indexed plates • Plates.sqlite (${formatBytes(cd.db_size_bytes)})</div>
        </div>
        <a class="btn btn-primary btn-sm artifact-link" href="${escapeHtml(cd.download_url)}" download="ChartData.zip">⬇️ Download ChartData.zip</a>
      </div>
    `);
  } else {
    rows.push(`
      <div class="artifact-row">
        <div class="artifact-info">
          <div class="artifact-name">📦 ChartData.zip</div>
          <div class="artifact-meta">Not generated yet — click "Download FAA Data &amp; Generate Dynon Plates" or "Generate" above.</div>
        </div>
      </div>
    `);
  }

  container.innerHTML = rows.join("");
}

// Real-Time Callback from Python to JS
window.__onPipelineProgress = function(p) {
  updateBackgroundTaskPill(p);
  const progressCard = document.getElementById("progress-card");
  const statusEl = document.getElementById("prog-status");
  const fillEl = document.getElementById("prog-fill");
  const etaEl = document.getElementById("prog-eta");
  const mStage = document.getElementById("m-stage");
  const mSpeed = document.getElementById("m-speed");
  const mVol = document.getElementById("m-vol");
  const pauseBtn = document.getElementById("btn-pipeline-pause");
  const stopBtn = document.getElementById("btn-pipeline-stop");
  const doneBtn = document.getElementById("btn-pipeline-done");
  const dismissBtn = document.getElementById("btn-prog-dismiss");

  if (p.is_stopped || p.stage === "stopped") {
    isPipelineRunning = false;
    isPipelinePaused = false;
    setPipelineActionButtonsEnabled(true);

    if (progressCard) {
      progressCard.classList.remove("completed", "error");
      progressCard.classList.add("stopped");
    }

    statusEl.textContent = p.status || "🛑 Pipeline stopped by user";
    statusEl.style.color = "#f53232";
    etaEl.textContent = "Stopped";

    mStage.textContent = "STOPPED";
    mSpeed.textContent = "--";
    mVol.textContent = "--";

    if (pauseBtn) pauseBtn.style.display = "none";
    if (stopBtn) stopBtn.style.display = "none";
    if (doneBtn) doneBtn.classList.remove("hidden");
    if (dismissBtn) dismissBtn.classList.remove("hidden");
    return;
  }

  if (p.stage === "error") {
    isPipelineRunning = false;
    isPipelinePaused = false;
    setPipelineActionButtonsEnabled(true);

    if (progressCard) {
      progressCard.classList.remove("completed", "stopped");
      progressCard.classList.add("error");
    }

    statusEl.textContent = `Error: ${p.error}`;
    statusEl.style.color = "#f53232";
    etaEl.textContent = "Failed";

    mStage.textContent = "ERROR";
    mSpeed.textContent = "--";
    mVol.textContent = "--";

    if (pauseBtn) pauseBtn.style.display = "none";
    if (stopBtn) stopBtn.style.display = "none";
    if (doneBtn) doneBtn.classList.remove("hidden");
    if (dismissBtn) dismissBtn.classList.remove("hidden");
    return;
  }

  if (p.stage === "complete") {
    isPipelineRunning = false;
    isPipelinePaused = false;
    setPipelineActionButtonsEnabled(true);

    if (progressCard) {
      progressCard.classList.remove("stopped", "error");
      progressCard.classList.add("completed");
    }

    fillEl.style.width = "100%";
    statusEl.style.color = "#10b981";
    etaEl.textContent = "Done";

    if (p.summary && p.summary.saved_file) {
      statusEl.textContent = `Completed! Saved: ${p.summary.saved_file.split("/").pop()}`;
    } else if (p.summary && p.summary.output_dir) {
      statusEl.textContent = `Completed! Saved to: ${p.summary.output_dir}`;
    } else {
      statusEl.textContent = p.status || "Completed Successfully!";
    }

    mStage.textContent = "COMPLETE";
    mSpeed.textContent = "Finished";
    mVol.textContent = "All Volumes";

    if (pauseBtn) pauseBtn.style.display = "none";
    if (stopBtn) stopBtn.style.display = "none";
    if (doneBtn) doneBtn.classList.remove("hidden");
    if (dismissBtn) dismissBtn.classList.remove("hidden");
    return;
  }

  statusEl.textContent = p.status || "";
  statusEl.style.color = "#00d7f5";
  const pct = Math.round((p.progress || 0) * 100);
  fillEl.style.width = `${pct}%`;

  if (p.eta) etaEl.textContent = `ETA: ${p.eta}`;
  if (p.stage) mStage.textContent = p.stage.toUpperCase();
  if (p.speed) mSpeed.textContent = p.speed;
  if (p.volume) mVol.textContent = p.volume;
};
