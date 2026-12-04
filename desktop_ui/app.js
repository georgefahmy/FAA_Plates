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
let isAuthenticatedUser = false;
let currentUser = null;
let appVersion = "2.0.0";
let lastArtifactsData = null;
let toastTimer = null;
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
  initAuthAndProfileUI();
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

  if (isWebMode) {
    const navTabs = document.getElementById("nav-tabs");
    const tabDynon = document.getElementById("tab-btn-dynon");
    const emptyDlBtn = document.getElementById("btn-empty-download-cycle");
    const bgPill = document.getElementById("bg-task-pill");
    if (navTabs) navTabs.classList.toggle("hidden", !isAdminUser);
    if (tabDynon) tabDynon.classList.toggle("hidden", !isAdminUser);
    if (emptyDlBtn) emptyDlBtn.classList.toggle("hidden", !isAdminUser);
    if (!isAdminUser) {
      if (bgPill) bgPill.classList.add("hidden");
      stopPipelinePolling();
      switchTab("viewer");
    }
  }

  if (banner) {
    banner.classList.toggle("hidden", !disabled);
    if (disabled) {
      banner.textContent = "🔒 Dynon package generation and server cycle downloads are restricted to administrators.";
    }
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

  if (data.app_version) {
    appVersion = String(data.app_version);
  }
  if (data.chartdata_workers) {
    serverChartdataWorkers = Number(data.chartdata_workers) || 2;
  }
  installedEditions = data.installed_editions || [];
  installedDucNames = new Set(
    ((data.artifacts && data.artifacts.duc_files) || []).map(d => d.name)
  );
  isAdminUser = data.is_admin !== false;
  isAuthenticatedUser = Boolean(data.authenticated);
  currentUser = data.user || null;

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
    updateAuthUI();
    applyAdminControlState();
    if (isAdminUser) {
      if (data.artifacts) {
        lastArtifactsData = data.artifacts;
        renderWebArtifacts(data.artifacts);
      }
      if (data.pipeline && data.pipeline.running) {
        showRunningProgressCard(data.pipeline);
        startPipelinePolling();
      }
    }
  }
}

// ==========================================================================
// Tabs & Views
// ==========================================================================
function switchTab(tabName) {
  if (tabName === "dynon" && isWebMode && !isAdminUser) {
    tabName = "viewer";
  }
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

// Global Keyboard Navigation (Arrow Keys & Modal Escape)
window.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    closeUserMenu();
    closeAuthModal();
    closeProfileModal();
    return;
  }

  const authModal = document.getElementById("auth-modal");
  const profileModal = document.getElementById("profile-modal");
  if ((authModal && !authModal.classList.contains("hidden")) ||
      (profileModal && !profileModal.classList.contains("hidden"))) {
    return;
  }

  const viewerTab = document.getElementById("view-viewer");
  if (!viewerTab || !viewerTab.classList.contains("active")) return;

  // Don't intercept when user is typing in an input field or textarea
  const tag = (e.target.tagName || "").toUpperCase();
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || e.target.isContentEditable) return;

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
  if (isWebMode && !isAuthenticatedUser) {
    openAuthModal("login", "Sign in or create a free account to download enhanced PNG and PDF plates.");
    return;
  }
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
      if (resp.status === 401) {
        isAuthenticatedUser = false;
        currentUser = null;
        updateAuthUI();
        if (btn) btn.innerHTML = origText;
        openAuthModal("login", "Please sign in to download enhanced PNG and PDF plates.");
        return;
      }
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
  if (!isWebMode || !isAdminUser) return;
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
          lastArtifactsData = state.artifacts;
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
  lastArtifactsData = artifacts;

  const rows = [];
  const cd = artifacts.chartdata;
  if (cd && cd.available) {
    const zipDetail = cd.zip_ready && cd.zip_size_bytes > 0
      ? ` • Archive ready (${formatBytes(cd.zip_size_bytes)})`
      : "";
    const actionBtn = isAuthenticatedUser
      ? `<a class="btn btn-primary btn-sm artifact-link" href="${escapeHtml(cd.download_url)}" download="ChartData.zip">⬇️ Download ChartData.zip</a>`
      : `<button type="button" class="btn btn-primary btn-sm btn-locked artifact-link" onclick="openAuthModal('login', 'Sign in or create a free account to download the complete Dynon ChartData.zip package.')">🔒 Sign In to Download ChartData.zip</button>`;
    rows.push(`
      <div class="artifact-row">
        <div class="artifact-info">
          <div class="artifact-name">📦 ChartData.zip (Dynon SkyView Package)</div>
          <div class="artifact-meta">${cd.plate_count.toLocaleString()} indexed plates • Plates.sqlite (${formatBytes(cd.db_size_bytes)})${zipDetail}</div>
        </div>
        ${actionBtn}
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

  const se = artifacts.shared_export;
  if (se && se.enabled) {
    const label = escapeHtml(se.label || "Shared Drive");
    const statusMeta = se.synced
      ? `Synced to ${label} (${formatBytes(se.size_bytes)}) • Updated ${formatDateShort(se.modified_iso)}`
      : `Not synced to ${label} yet`;
    const syncBtn = (isAuthenticatedUser && isAdminUser && cd && cd.available)
      ? `<button type="button" class="btn btn-secondary btn-sm artifact-link" onclick="syncChartDataToShared(this)">📤 Sync Now</button>`
      : "";
    rows.push(`
      <div class="artifact-row">
        <div class="artifact-info">
          <div class="artifact-name">💾 ${label} Shared Drive (${escapeHtml(se.filename || "ChartData.zip")})</div>
          <div class="artifact-meta">${statusMeta}</div>
        </div>
        ${syncBtn}
      </div>
    `);
  }

  container.innerHTML = rows.join("");
}

async function syncChartDataToShared(btn) {
  if (!isWebMode || !isAdminUser) return;
  const origText = btn ? btn.innerHTML : "";
  if (btn) {
    btn.disabled = true;
    btn.innerHTML = "⏳ Syncing...";
  }
  try {
    const resp = await fetch("/api/artifacts/sync-shared", { method: "POST" });
    const data = await resp.json();
    if (!resp.ok) {
      throw new Error(data.detail || `Sync failed (${resp.status})`);
    }
    if (data.artifacts) {
      renderWebArtifacts(data.artifacts);
    }
    showToast(`Synced ChartData.zip to ${(data.shared_export && data.shared_export.label) || "Shared Drive"}.`);
  } catch (err) {
    console.error("Shared drive sync failed:", err);
    showToast(`Sync failed: ${err.message || err}`);
    if (btn) {
      btn.disabled = false;
      btn.innerHTML = origText;
    }
  }
}

// ==========================================================================
// Web Mode Authentication, Account Menu, Profile & Feedback
// ==========================================================================
function showToast(message) {
  const toast = document.getElementById("app-toast");
  if (!toast) return;
  toast.textContent = message;
  toast.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    toast.classList.add("hidden");
  }, 3200);
}

function setMsgBox(elId, text) {
  const el = document.getElementById(elId);
  if (!el) return;
  if (text) {
    el.textContent = text;
    el.classList.remove("hidden");
  } else {
    el.textContent = "";
    el.classList.add("hidden");
  }
}

function formatDateShort(iso) {
  if (!iso) return "—";
  try {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "—";
    return d.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
  } catch {
    return "—";
  }
}

function closeUserMenu() {
  const menu = document.getElementById("user-account-menu");
  const btn = document.getElementById("btn-auth-open");
  if (menu) menu.classList.add("hidden");
  if (btn) btn.setAttribute("aria-expanded", "false");
}

function updateAuthUI() {
  if (!isWebMode) return;

  const verText = `v${appVersion}`;
  const verBadge = document.getElementById("app-version-badge");
  const footerVer = document.getElementById("footer-version");
  const profileVer = document.getElementById("profile-version-pill");
  if (verBadge) verBadge.textContent = verText;
  if (footerVer) footerVer.textContent = verText;
  if (profileVer) profileVer.textContent = verText;

  const authBtn = document.getElementById("btn-auth-open");
  const menuEmail = document.getElementById("user-menu-email");
  const menuRole = document.getElementById("user-menu-role");

  if (authBtn) {
    if (isAuthenticatedUser && currentUser) {
      const label = currentUser.displayName || (currentUser.email || "").split("@")[0] || "Account";
      authBtn.textContent = `👤 ${label} ▾`;
      authBtn.className = "btn btn-secondary btn-sm";
      authBtn.title = `Signed in as ${currentUser.email}`;
    } else {
      authBtn.textContent = "Sign In";
      authBtn.className = "btn btn-primary btn-sm";
      authBtn.title = "Sign in or create a free account to download enhanced plates";
    }
  }

  if (menuEmail) {
    menuEmail.textContent = (isAuthenticatedUser && currentUser) ? currentUser.email : "";
  }
  if (menuRole) {
    menuRole.classList.toggle("hidden", !(isAuthenticatedUser && isAdminUser));
  }
  if (!isAuthenticatedUser) {
    closeUserMenu();
  }

  const pngBtn = document.getElementById("btn-save-png");
  const pdfBtn = document.getElementById("btn-save-pdf");
  if (pngBtn) {
    pngBtn.textContent = isAuthenticatedUser ? "⬇️ PNG" : "🔒 PNG";
    pngBtn.title = isAuthenticatedUser ? "Save Enhanced PNG" : "Sign in to download Enhanced PNG";
    pngBtn.classList.toggle("btn-locked", !isAuthenticatedUser);
  }
  if (pdfBtn) {
    pdfBtn.textContent = isAuthenticatedUser ? "⬇️ PDF" : "🔒 PDF";
    pdfBtn.title = isAuthenticatedUser ? "Save Enhanced Vector PDF" : "Sign in to download Enhanced Vector PDF";
    pdfBtn.classList.toggle("btn-locked", !isAuthenticatedUser);
  }

  if (lastArtifactsData) {
    renderWebArtifacts(lastArtifactsData);
  }
}

function switchAuthTab(mode) {
  const isReg = mode === "register";
  const tabLogin = document.getElementById("auth-tab-login");
  const tabReg = document.getElementById("auth-tab-register");
  const formLogin = document.getElementById("auth-login-form");
  const formReg = document.getElementById("auth-register-form");
  if (tabLogin) {
    tabLogin.classList.toggle("active", !isReg);
    tabLogin.setAttribute("aria-selected", String(!isReg));
  }
  if (tabReg) {
    tabReg.classList.toggle("active", isReg);
    tabReg.setAttribute("aria-selected", String(isReg));
  }
  if (formLogin) formLogin.classList.toggle("hidden", isReg);
  if (formReg) formReg.classList.toggle("hidden", !isReg);
  setMsgBox("auth-login-error", "");
  setMsgBox("auth-reg-error", "");
}

function openAuthModal(mode = "login", contextReason = "") {
  const modal = document.getElementById("auth-modal");
  if (!modal) return;
  closeUserMenu();
  switchAuthTab(mode);
  const banner = document.getElementById("auth-context-banner");
  if (banner) {
    if (contextReason) {
      banner.textContent = contextReason;
      banner.classList.remove("hidden");
    } else {
      banner.textContent = "";
      banner.classList.add("hidden");
    }
  }
  modal.classList.remove("hidden");
  const focusEl = document.getElementById(mode === "register" ? "auth-reg-email" : "auth-login-email");
  if (focusEl) setTimeout(() => focusEl.focus(), 20);
}

function closeAuthModal() {
  const modal = document.getElementById("auth-modal");
  if (modal) modal.classList.add("hidden");
}

function switchProfileTab(tab) {
  const current = (tab === "security" || tab === "feedback") ? tab : "overview";
  const mapping = [
    ["overview", "profile-tab-overview", "profile-pane-overview"],
    ["security", "profile-tab-security", "profile-pane-security"],
    ["feedback", "profile-tab-feedback", "profile-pane-feedback"],
  ];
  mapping.forEach(([key, tabId, paneId]) => {
    const t = document.getElementById(tabId);
    const p = document.getElementById(paneId);
    const active = key === current;
    if (t) {
      t.classList.toggle("active", active);
      t.setAttribute("aria-selected", String(active));
    }
    if (p) p.classList.toggle("hidden", !active);
  });
}

async function openProfileModal(tab = "overview") {
  if (!isAuthenticatedUser) {
    openAuthModal("login", "Sign in to view your profile, preferences, or send feedback.");
    return;
  }
  closeUserMenu();
  const modal = document.getElementById("profile-modal");
  if (!modal) return;
  switchProfileTab(tab);
  setMsgBox("profile-update-msg", "");
  setMsgBox("profile-update-err", "");
  setMsgBox("profile-pw-msg", "");
  setMsgBox("profile-pw-err", "");
  setMsgBox("profile-delete-err", "");
  setMsgBox("profile-feedback-msg", "");
  setMsgBox("profile-feedback-err", "");
  modal.classList.remove("hidden");

  try {
    const resp = await fetch("/api/account/profile");
    if (resp.status === 401) {
      closeProfileModal();
      isAuthenticatedUser = false;
      currentUser = null;
      updateAuthUI();
      openAuthModal("login");
      return;
    }
    if (!resp.ok) return;
    const data = await resp.json();
    const u = data.user || {};
    const stats = data.stats || {};
    currentUser = u;

    const emailEl = document.getElementById("profile-email-val");
    const roleEl = document.getElementById("profile-role-val");
    const createdEl = document.getElementById("profile-created-val");
    const lastEl = document.getElementById("profile-last-login-val");
    const dlEl = document.getElementById("profile-downloads-val");
    const nameInput = document.getElementById("profile-display-name");
    const aptInput = document.getElementById("profile-home-airport");

    if (emailEl) emailEl.textContent = u.email || "—";
    if (roleEl) roleEl.textContent = stats.isAdmin ? "Administrator" : "Pilot Account";
    if (createdEl) createdEl.textContent = formatDateShort(u.createdAt);
    if (lastEl) lastEl.textContent = formatDateShort(u.lastLoginAt);
    if (dlEl) dlEl.textContent = String(stats.downloadCount ?? 0);
    if (nameInput) nameInput.value = u.displayName || "";
    if (aptInput) aptInput.value = u.homeAirport || "";
  } catch (err) {
    console.error("Failed to fetch account profile:", err);
  }
}

function closeProfileModal() {
  const modal = document.getElementById("profile-modal");
  if (modal) modal.classList.add("hidden");
}

async function refreshAdminDataAfterLogin() {
  if (!isWebMode || !isAdminUser) return;
  try {
    const resp = await fetch("/api/init");
    if (!resp.ok) return;
    const data = await resp.json();
    if (data.chartdata_workers) {
      serverChartdataWorkers = Number(data.chartdata_workers) || 2;
    }
    installedEditions = data.installed_editions || [];
    installedDucNames = new Set(
      ((data.artifacts && data.artifacts.duc_files) || []).map(d => d.name)
    );
    availableEditionsList = data.available_editions || [];
    dynonNavList = data.dynon_databases || [];
    refreshServerOptionBadges();
    if (data.artifacts) {
      lastArtifactsData = data.artifacts;
      renderWebArtifacts(data.artifacts);
    }
    applyAdminControlState();
    if (data.pipeline && data.pipeline.running) {
      showRunningProgressCard(data.pipeline);
      startPipelinePolling();
    }
  } catch (err) {
    console.error("Failed to load admin data after login:", err);
  }
}

async function handleSignOut() {
  closeUserMenu();
  stopPipelinePolling();
  try {
    await fetch("/api/auth/logout", { method: "POST" });
  } catch (err) {
    console.error("Sign out failed:", err);
  }
  isAuthenticatedUser = false;
  currentUser = null;
  lastArtifactsData = null;
  try {
    const initResp = await fetch("/api/init");
    if (initResp.ok) {
      const initData = await initResp.json();
      isAdminUser = initData.is_admin !== false;
    }
  } catch {
    isAdminUser = false;
  }
  updateAuthUI();
  applyAdminControlState();
  showToast("Signed out.");
}

function initAuthAndProfileUI() {
  const authBtn = document.getElementById("btn-auth-open");
  const userMenu = document.getElementById("user-account-menu");
  if (authBtn) {
    authBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      if (!isAuthenticatedUser) {
        openAuthModal("login");
        return;
      }
      if (userMenu) {
        const willShow = userMenu.classList.contains("hidden");
        userMenu.classList.toggle("hidden", !willShow);
        authBtn.setAttribute("aria-expanded", String(willShow));
      }
    });
  }

  document.addEventListener("click", (e) => {
    const wrap = document.getElementById("user-menu-wrap");
    if (wrap && !wrap.contains(e.target)) {
      closeUserMenu();
    }
  });

  document.getElementById("user-menu-profile-btn")?.addEventListener("click", () => openProfileModal("overview"));
  document.getElementById("user-menu-feedback-btn")?.addEventListener("click", () => openProfileModal("feedback"));
  document.getElementById("footer-feedback-btn")?.addEventListener("click", () => openProfileModal("feedback"));
  document.getElementById("user-menu-signout-btn")?.addEventListener("click", handleSignOut);

  document.getElementById("auth-tab-login")?.addEventListener("click", () => switchAuthTab("login"));
  document.getElementById("auth-tab-register")?.addEventListener("click", () => switchAuthTab("register"));
  document.getElementById("close-auth-modal-btn")?.addEventListener("click", closeAuthModal);
  document.querySelectorAll(".auth-cancel-btn").forEach(btn => {
    btn.addEventListener("click", closeAuthModal);
  });
  document.getElementById("auth-modal")?.addEventListener("click", (e) => {
    if (e.target && e.target.id === "auth-modal") closeAuthModal();
  });

  document.getElementById("close-profile-modal-btn")?.addEventListener("click", closeProfileModal);
  document.getElementById("profile-modal")?.addEventListener("click", (e) => {
    if (e.target && e.target.id === "profile-modal") closeProfileModal();
  });
  document.getElementById("profile-tab-overview")?.addEventListener("click", () => switchProfileTab("overview"));
  document.getElementById("profile-tab-security")?.addEventListener("click", () => switchProfileTab("security"));
  document.getElementById("profile-tab-feedback")?.addEventListener("click", () => switchProfileTab("feedback"));

  // Login submit
  document.getElementById("auth-login-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    setMsgBox("auth-login-error", "");
    const email = (document.getElementById("auth-login-email")?.value || "").trim();
    const password = document.getElementById("auth-login-password")?.value || "";
    const rememberMe = Boolean(document.getElementById("auth-login-remember")?.checked);
    const submitBtn = document.getElementById("auth-login-submit");
    if (submitBtn) submitBtn.disabled = true;

    try {
      const resp = await fetch("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email, password, rememberMe }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        setMsgBox("auth-login-error", data.detail || "Sign in failed.");
        return;
      }
      isAuthenticatedUser = true;
      currentUser = data.user || null;
      isAdminUser = Boolean(data.is_admin);
      document.getElementById("auth-login-password").value = "";
      closeAuthModal();
      updateAuthUI();
      applyAdminControlState();
      if (isAdminUser) {
        refreshAdminDataAfterLogin();
      }
      showToast(`Signed in as ${currentUser?.displayName || currentUser?.email || email}`);
    } catch (err) {
      setMsgBox("auth-login-error", err.message || "Network error during sign in.");
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  });

  // Register submit
  document.getElementById("auth-register-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    setMsgBox("auth-reg-error", "");
    const displayName = (document.getElementById("auth-reg-name")?.value || "").trim();
    const homeAirport = (document.getElementById("auth-reg-airport")?.value || "").trim().toUpperCase();
    const email = (document.getElementById("auth-reg-email")?.value || "").trim();
    const password = document.getElementById("auth-reg-password")?.value || "";
    const confirm = document.getElementById("auth-reg-confirm")?.value || "";
    const termsAccepted = Boolean(document.getElementById("auth-reg-terms")?.checked);

    if (password !== confirm) {
      setMsgBox("auth-reg-error", "Passwords do not match.");
      return;
    }
    if (!termsAccepted) {
      setMsgBox("auth-reg-error", "Please accept the Terms & Conditions and Privacy Policy.");
      return;
    }

    const submitBtn = document.getElementById("auth-reg-submit");
    if (submitBtn) submitBtn.disabled = true;

    try {
      const resp = await fetch("/api/auth/register", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          displayName,
          homeAirport,
          email,
          password,
          rememberMe: true,
          termsAccepted: true,
        }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        setMsgBox("auth-reg-error", data.detail || "Could not create account.");
        return;
      }
      isAuthenticatedUser = true;
      currentUser = data.user || null;
      isAdminUser = Boolean(data.is_admin);
      document.getElementById("auth-reg-password").value = "";
      document.getElementById("auth-reg-confirm").value = "";
      closeAuthModal();
      updateAuthUI();
      applyAdminControlState();
      if (isAdminUser) {
        refreshAdminDataAfterLogin();
      }
      showToast("Account created! Downloads are now enabled.");
    } catch (err) {
      setMsgBox("auth-reg-error", err.message || "Network error during registration.");
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  });

  // Profile update
  document.getElementById("profile-update-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    setMsgBox("profile-update-msg", "");
    setMsgBox("profile-update-err", "");
    const displayName = (document.getElementById("profile-display-name")?.value || "").trim();
    const homeAirport = (document.getElementById("profile-home-airport")?.value || "").trim().toUpperCase();

    try {
      const resp = await fetch("/api/account/profile", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ displayName, homeAirport }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        setMsgBox("profile-update-err", data.detail || "Could not update profile.");
        return;
      }
      currentUser = data.user || currentUser;
      updateAuthUI();
      setMsgBox("profile-update-msg", "Profile updated.");
    } catch (err) {
      setMsgBox("profile-update-err", err.message || "Network error.");
    }
  });

  // Change password
  document.getElementById("profile-password-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    setMsgBox("profile-pw-msg", "");
    setMsgBox("profile-pw-err", "");
    const currentPassword = document.getElementById("profile-current-pw")?.value || "";
    const newPassword = document.getElementById("profile-new-pw")?.value || "";
    const confirm = document.getElementById("profile-confirm-pw")?.value || "";
    if (newPassword !== confirm) {
      setMsgBox("profile-pw-err", "New passwords do not match.");
      return;
    }

    try {
      const resp = await fetch("/api/account/password", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ currentPassword, newPassword }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        setMsgBox("profile-pw-err", data.detail || "Could not update password.");
        return;
      }
      document.getElementById("profile-current-pw").value = "";
      document.getElementById("profile-new-pw").value = "";
      document.getElementById("profile-confirm-pw").value = "";
      setMsgBox("profile-pw-msg", "Password updated successfully.");
    } catch (err) {
      setMsgBox("profile-pw-err", err.message || "Network error.");
    }
  });

  // Delete account
  document.getElementById("profile-delete-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    setMsgBox("profile-delete-err", "");
    const currentPassword = document.getElementById("profile-delete-pw")?.value || "";
    const confirm = (document.getElementById("profile-delete-confirm")?.value || "").trim();

    try {
      const resp = await fetch("/api/account", {
        method: "DELETE",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ currentPassword, confirm }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        setMsgBox("profile-delete-err", data.detail || "Could not delete account.");
        return;
      }
      document.getElementById("profile-delete-pw").value = "";
      document.getElementById("profile-delete-confirm").value = "";
      closeProfileModal();
      stopPipelinePolling();
      isAuthenticatedUser = false;
      currentUser = null;
      isAdminUser = false;
      lastArtifactsData = null;
      updateAuthUI();
      applyAdminControlState();
      showToast("Your account has been permanently deleted.");
    } catch (err) {
      setMsgBox("profile-delete-err", err.message || "Network error.");
    }
  });

  // Feedback submit
  document.getElementById("profile-feedback-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    setMsgBox("profile-feedback-msg", "");
    setMsgBox("profile-feedback-err", "");
    const category = document.getElementById("profile-feedback-category")?.value || "general";
    const message = (document.getElementById("profile-feedback-message")?.value || "").trim();
    if (!message) {
      setMsgBox("profile-feedback-err", "Please enter your feedback message.");
      return;
    }

    try {
      const resp = await fetch("/api/feedback", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ category, message }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        setMsgBox("profile-feedback-err", data.detail || "Could not submit feedback.");
        return;
      }
      document.getElementById("profile-feedback-message").value = "";
      setMsgBox("profile-feedback-msg", "Thank you — your feedback was submitted.");
    } catch (err) {
      setMsgBox("profile-feedback-err", err.message || "Network error.");
    }
  });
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
