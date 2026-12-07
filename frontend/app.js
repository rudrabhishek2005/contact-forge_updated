let form;
let companyInput;
let maxInput;
let searchBtn;
let btnLabel;
let btnSpinner;
let statusEl;
let summaryEl;
let resultsEl;
let resultsBody;
let filterInput;
let emptyFilter;
let exportBtn;
let exportBtnResults;
let websiteLink;
let candidatesSection;
let candidatesQueryEl;
let candidatesGrid;

let latestContacts = [];
let latestCompany = "";
let xlsxReady = false;

let bulkParsedData = null;
let bulkRunning = false;
let bulkAbortRequested = false;
let bulkBreakdownItems = [];
let intelJobsAutoScanned = false;
let intelJobsScanning = false;
let intelPlacementsAutoScanned = false;
let intelPlacementsScanning = false;

function formatApiError(data, fallback) {
  const detail = data?.detail;
  if (typeof detail === "string" && detail.trim()) return detail;
  if (Array.isArray(detail) && detail.length) {
    return detail.map((d) => d?.msg || JSON.stringify(d)).join("; ");
  }
  if (detail && typeof detail === "object") return detail.msg || JSON.stringify(detail);
  return fallback || "Request failed";
}

function redirectToLogin() {
  window.location.href = "/login";
}

function handleUnauthorized(res) {
  if (res.status === 401) {
    redirectToLogin();
    return true;
  }
  return false;
}

function setLoading(loading) {
  if (!searchBtn || !btnLabel || !btnSpinner) return;
  searchBtn.disabled = loading;
  btnSpinner.hidden = !loading;
  btnLabel.textContent = loading ? "Searching…" : "Search HR contacts";
}

function showStatus(message, type = "loading") {
  if (!statusEl) return;
  statusEl.hidden = false;
  statusEl.className = `status ${type}`;
  statusEl.textContent = message;
}

function hideStatus() {
  if (statusEl) statusEl.hidden = true;
}

function hideCandidates() {
  if (candidatesSection) candidatesSection.hidden = true;
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function renderRows(contacts) {
  if (!resultsBody || !resultsEl || !emptyFilter || !filterInput) return;

  const q = filterInput.value.trim().toLowerCase();
  const filtered = !q
    ? contacts
    : contacts.filter((c) => {
        const blob = [c.name, c.company, c.email, c.designation, c.source]
          .filter(Boolean)
          .join(" ")
          .toLowerCase();
        return blob.includes(q);
      });

  resultsBody.innerHTML = filtered
    .map((c) => {
      const email = c.email
        ? `<a href="mailto:${escapeHtml(c.email)}">${escapeHtml(c.email)}</a>`
        : "—";
      const conf = typeof c.confidence === "number" ? Math.round(c.confidence * 100) + "%" : "—";
      const sourceLabel = c.source || "hunter.io";
      return `
        <tr>
          <td>${escapeHtml(c.name || "—")}</td>
          <td>${escapeHtml(c.company || "—")}</td>
          <td class="email">${email}</td>
          <td>${escapeHtml(c.designation || "—")}</td>
          <td><span class="confidence">${conf}</span></td>
          <td>${escapeHtml(sourceLabel)}</td>
        </tr>
      `;
    })
    .join("");

  emptyFilter.hidden = filtered.length > 0 || contacts.length === 0;
  resultsEl.hidden = contacts.length === 0;
}

function renderSummary(data) {
  if (!summaryEl) return;
  summaryEl.hidden = false;
  document.getElementById("summary-company").textContent = data.company_name || "Results";
  document.getElementById("summary-message").textContent = data.message || "";
  document.getElementById("stat-count").textContent = String(data.contacts?.length || 0);
  document.getElementById("stat-domain").textContent = data.domain || "—";

  if (data.website && websiteLink) {
    websiteLink.hidden = false;
    websiteLink.href = data.website;
  } else if (websiteLink) {
    websiteLink.hidden = true;
  }

  const hasContacts = !!(data.contacts && data.contacts.length);
  if (exportBtn) exportBtn.hidden = !hasContacts;
  if (exportBtnResults) exportBtnResults.hidden = !hasContacts;

  if (data.hunter_key_stats?.length) {
    window.ContactForgeKeys?.updateKeyStatsFromResponse(
      data.hunter_key_stats,
      data.active_key_index
    );
  }
  window.ContactForgeKeys?.updateLiveCreditsDisplay?.();
}

function loadXlsx() {
  return new Promise((resolve, reject) => {
    if (typeof XLSX !== "undefined") {
      xlsxReady = true;
      resolve();
      return;
    }
    if (xlsxReady) {
      resolve();
      return;
    }
    const script = document.createElement("script");
    script.src = "https://cdn.jsdelivr.net/npm/xlsx@0.18.5/dist/xlsx.full.min.js";
    script.async = true;
    script.onload = () => {
      xlsxReady = true;
      resolve();
    };
    script.onerror = () => reject(new Error("Could not load Excel library"));
    document.head.appendChild(script);
  });
}

async function downloadExcel(contacts) {
  if (!contacts.length) return;
  const filename = `${(latestCompany || "contacts").replace(/\s+/g, "_").toLowerCase()}_contacts.xlsx`;

  try {
    const res = await fetch("/api/export-excel", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify({ contacts, filename }),
    });
    if (handleUnauthorized(res)) return;
    if (res.ok) {
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      return;
    }
  } catch (_) {}

  try {
    await loadXlsx();
  } catch (_) {
    showStatus("Could not export Excel file. Please try again.", "error");
    return;
  }

  const rows = contacts.map((c) => ({
    "Company name": c.company || "",
    Name: c.name || "",
    Email: c.email || "",
    Designation: c.designation || "",
  }));

  const worksheet = XLSX.utils.json_to_sheet(rows, {
    header: ["Company name", "Name", "Email", "Designation"],
  });
  worksheet["!cols"] = [{ wch: 24 }, { wch: 28 }, { wch: 36 }, { wch: 30 }];

  const workbook = XLSX.utils.book_new();
  XLSX.utils.book_append_sheet(workbook, worksheet, "Contacts");
  XLSX.writeFile(workbook, filename);
}

function bindExport(btn) {
  if (!btn) return;
  btn.addEventListener("click", () => downloadExcel(latestContacts));
}

async function resolveCompanyCandidates(query) {
  setLoading(true);
  hideCandidates();
  if (summaryEl) summaryEl.hidden = true;
  if (resultsEl) resultsEl.hidden = true;
  showStatus(`Searching Google & web for companies matching "${query}"…`, "loading");

  try {
    const res = await fetch("/api/company/candidates", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify({ query }),
    });

    if (handleUnauthorized(res)) return [];
    if (!res.ok) return [];

    const data = await res.json();
    return data.candidates || [];
  } catch (_) {
    return [];
  } finally {
    setLoading(false);
  }
}

function renderCandidates(query, candidates) {
  if (!candidatesSection || !candidatesGrid) return;

  if (candidatesQueryEl) candidatesQueryEl.textContent = query;
  candidatesSection.hidden = false;

  candidatesGrid.innerHTML = candidates
    .map((c, i) => {
      const logoUrl = c.logo || `https://www.google.com/s2/favicons?domain=${c.domain}&sz=128`;
      return `
        <div class="candidate-card">
          <div class="candidate-card-header">
            <img
              src="${escapeHtml(logoUrl)}"
              alt="${escapeHtml(c.company_name)} logo"
              class="candidate-logo"
              onerror="this.onerror=null; this.src='https://www.google.com/s2/favicons?domain=${escapeHtml(c.domain)}&sz=128';"
            />
            <div class="candidate-card-info">
              <h4 class="candidate-name">${escapeHtml(c.company_name)}</h4>
              <a href="${escapeHtml(c.website)}" target="_blank" rel="noopener" class="candidate-domain">${escapeHtml(c.domain)} ↗</a>
            </div>
          </div>
          <p class="candidate-desc">${escapeHtml(c.description || "Company web presence")}</p>
          <button type="button" class="btn-select-candidate" data-index="${i}">
            <span>Find HR Contacts</span>
            <span class="arrow">→</span>
          </button>
        </div>
      `;
    })
    .join("");

  candidatesGrid.querySelectorAll(".btn-select-candidate").forEach((btn) => {
    btn.addEventListener("click", () => {
      const idx = Number(btn.getAttribute("data-index"));
      const selected = candidates[idx];
      if (selected) {
        fetchHRContactsForCompany(selected.company_name, selected.domain);
      }
    });
  });
}

async function fetchHRContactsForCompany(companyName, targetDomain) {
  hideCandidates();
  setLoading(true);
  if (summaryEl) summaryEl.hidden = true;
  if (resultsEl) resultsEl.hidden = true;

  const domainLabel = targetDomain ? ` (${targetDomain})` : "";
  showStatus(`Fetching HR & leadership contacts for ${companyName}${domainLabel} via Hunter.io…`, "loading");

  await window.ContactForgeKeys?.whenReady?.();
  const store = window.ContactForgeKeys?.loadKeyStore() || { keys: [] };
  const keys = window.ContactForgeKeys?.getKeyList(store) || [];
  const activeIndex = window.ContactForgeKeys?.getActiveKeyIndex(store) || 0;
  const keyStates = window.ContactForgeKeys?.getKeyStatesForRequest(store) || [];

  try {
    const res = await fetch("/api/search", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify({
        company_name: companyName,
        domain: targetDomain || null,
        max_results: Number(maxInput?.value) || 50,
        hunter_api_keys: keys,
        active_key_index: activeIndex,
        key_states: keyStates,
      }),
    });

    if (handleUnauthorized(res)) return;

    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.detail || "Search failed");
    }

    latestContacts = data.contacts || [];
    latestCompany = data.company_name || companyName;
    hideStatus();
    renderSummary(data);
    renderRows(latestContacts);
    window.ContactForgeKeys?.checkAllKeys?.({ silent: true });

    if (!latestContacts.length) {
      showStatus(data.message || "No HR contacts found for this company.", "error");
    }
  } catch (err) {
    showStatus(err.message || "Something went wrong.", "error");
  } finally {
    setLoading(false);
  }
}

async function handleSearchSubmit() {
  const company = companyInput?.value.trim();
  if (!company) return;

  await window.ContactForgeKeys?.whenReady?.();

  const store = window.ContactForgeKeys?.loadKeyStore() || { keys: [] };
  const keys = window.ContactForgeKeys?.getKeyList(store) || [];

  if (!keys.length) {
    showStatus("Add at least one Hunter.io API key in Manage keys at the bottom.", "error");
    const panel = document.getElementById("api-dock-panel");
    if (panel) panel.hidden = false;
    return;
  }

  const candidates = await resolveCompanyCandidates(company);
  if (candidates && candidates.length > 0) {
    hideStatus();
    renderCandidates(company, candidates);
  } else {
    // If no candidates found from web search, run direct search
    fetchHRContactsForCompany(company, null);
  }
}

function initApp() {
  form = document.getElementById("search-form");
  companyInput = document.getElementById("company");
  maxInput = document.getElementById("max-results");
  searchBtn = document.getElementById("search-btn");
  btnLabel = searchBtn?.querySelector(".btn-label");
  btnSpinner = searchBtn?.querySelector(".btn-spinner");
  statusEl = document.getElementById("status");
  summaryEl = document.getElementById("summary");
  resultsEl = document.getElementById("results");
  resultsBody = document.getElementById("results-body");
  filterInput = document.getElementById("filter");
  emptyFilter = document.getElementById("empty-filter");
  exportBtn = document.getElementById("export-excel");
  exportBtnResults = document.getElementById("export-excel-results");
  websiteLink = document.getElementById("website-link");
  candidatesSection = document.getElementById("company-candidates");
  candidatesQueryEl = document.getElementById("candidates-query");
  candidatesGrid = document.getElementById("candidates-grid");

  if (!form || !companyInput) {
    console.error("ContactForge: search form not found");
    return;
  }

  bindExport(exportBtn);
  bindExport(exportBtnResults);

  const logoutBtn = document.getElementById("logout-btn");
  if (logoutBtn) {
    logoutBtn.addEventListener("click", async () => {
      try {
        await fetch("/api/auth/logout", {
          method: "POST",
          credentials: "same-origin",
        });
      } catch (_) {}
      redirectToLogin();
    });
  }

  if (filterInput) {
    filterInput.addEventListener("input", () => renderRows(latestContacts));
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    handleSearchSubmit();
  });

  companyInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      handleSearchSubmit();
    }
  });

  initBulkUpload();
  initIntelligenceModules();
  loadIntelligenceStats();
}

function getBulkCompanies() {
  if (!bulkParsedData?.rows?.length) return [];
  const companyCol = document.getElementById("excel-company-col")?.value;
  const domainCol = document.getElementById("excel-domain-col")?.value || "";
  if (!companyCol) return [];

  const seen = new Set();
  const list = [];
  for (const row of bulkParsedData.rows) {
    const rawCompany = String(row[companyCol] || "").trim();
    if (!rawCompany) continue;
    const rawDomain = domainCol ? String(row[domainCol] || "").trim() : "";
    const dedupeKey = `${rawCompany.toLowerCase()}||${rawDomain.toLowerCase()}`;
    if (seen.has(dedupeKey)) continue;
    seen.add(dedupeKey);
    list.push({
      company: rawCompany,
      domain: rawDomain || null,
    });
  }
  return list;
}

function updateBulkCompanyCount() {
  const countEl = document.getElementById("bulk-row-count");
  if (!countEl) return;
  const companies = getBulkCompanies();
  countEl.textContent = `${companies.length} ${companies.length === 1 ? "company" : "companies"}`;
}

function renderBulkBreakdown() {
  const section = document.getElementById("bulk-breakdown");
  const listEl = document.getElementById("bulk-breakdown-list");
  const summaryElLocal = document.getElementById("bulk-breakdown-summary");
  if (!section || !listEl || !summaryElLocal) return;

  if (!bulkBreakdownItems.length) {
    section.hidden = true;
    return;
  }

  section.hidden = false;
  const doneCount = bulkBreakdownItems.filter((item) => item.status !== "running").length;
  const withContacts = bulkBreakdownItems.filter((item) => item.count > 0).length;
  summaryElLocal.textContent = `${doneCount}/${bulkBreakdownItems.length} processed · ${withContacts} with contacts`;

  listEl.innerHTML = bulkBreakdownItems
    .map((item) => {
      const cls =
        item.status === "running"
          ? "running"
          : item.status === "error"
            ? "err"
            : item.count > 0
              ? "ok"
              : "empty";
      const badge =
        item.status === "running"
          ? "fetching…"
          : item.status === "error"
            ? "error"
            : `${item.count}`;
      return `<span class="breakdown-chip ${cls}" title="${escapeHtml(item.detail || "")}">${escapeHtml(item.company)} <strong>${escapeHtml(badge)}</strong></span>`;
    })
    .join("");
}

function setBulkRunningState(running) {
  bulkRunning = running;
  const startBtn = document.getElementById("bulk-start-btn");
  const stopBtn = document.getElementById("bulk-stop-btn");
  const changeBtn = document.getElementById("bulk-change-file");
  if (startBtn) {
    startBtn.disabled = running;
    const lbl = startBtn.querySelector(".btn-label");
    const spn = startBtn.querySelector(".btn-spinner");
    if (lbl) lbl.textContent = running ? "Fetching…" : "Fetch All Contacts";
    if (spn) spn.hidden = !running;
  }
  if (stopBtn) stopBtn.hidden = !running;
  if (changeBtn) changeBtn.disabled = running;
}

function updateBulkProgress(processed, total, message) {
  const wrap = document.getElementById("bulk-progress-wrap");
  const textEl = document.getElementById("bulk-progress-text");
  const pctEl = document.getElementById("bulk-progress-pct");
  const barEl = document.getElementById("bulk-progress-bar");
  if (!wrap) return;
  wrap.hidden = false;
  const pct = total > 0 ? Math.round((processed / total) * 100) : 0;
  if (textEl) textEl.textContent = message;
  if (pctEl) pctEl.textContent = `${pct}%`;
  if (barEl) barEl.style.width = `${pct}%`;
}

async function startBulkFetch() {
  if (bulkRunning) return;
  const companies = getBulkCompanies();
  if (!companies.length) {
    showStatus("No company names found in the selected column.", "error");
    return;
  }

  await window.ContactForgeKeys?.whenReady?.();
  const initialStore = window.ContactForgeKeys?.loadKeyStore() || { keys: [] };
  const initialKeys = window.ContactForgeKeys?.getKeyList(initialStore) || [];
  if (!initialKeys.length) {
    showStatus("Add at least one Hunter.io API key in Manage keys at the bottom.", "error");
    const panel = document.getElementById("api-dock-panel");
    if (panel) panel.hidden = false;
    return;
  }

  hideCandidates();
  hideStatus();
  bulkAbortRequested = false;
  setBulkRunningState(true);

  latestContacts = [];
  latestCompany = (bulkParsedData?.filename || "bulk_companies").replace(/\.[^.]+$/, "");
  bulkBreakdownItems = [];
  renderBulkBreakdown();

  const maxPerCompany = Number(document.getElementById("bulk-max-results")?.value) || 50;
  let processed = 0;

  for (const item of companies) {
    if (bulkAbortRequested) break;

    const entry = {
      company: item.company,
      status: "running",
      count: 0,
      detail: "Searching…",
    };
    bulkBreakdownItems.push(entry);
    renderBulkBreakdown();
    updateBulkProgress(
      processed,
      companies.length,
      `Fetching ${processed + 1} / ${companies.length}: ${item.company} (${latestContacts.length} contacts found)`
    );

    const store = window.ContactForgeKeys?.loadKeyStore() || { keys: [] };
    const keys = window.ContactForgeKeys?.getKeyList(store) || [];
    const activeIndex = window.ContactForgeKeys?.getActiveKeyIndex(store) || 0;
    const keyStates = window.ContactForgeKeys?.getKeyStatesForRequest(store) || [];

    try {
      const res = await fetch("/api/search", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify({
          company_name: item.company,
          domain: item.domain,
          max_results: maxPerCompany,
          hunter_api_keys: keys,
          active_key_index: activeIndex,
          key_states: keyStates,
        }),
      });

      if (handleUnauthorized(res)) {
        setBulkRunningState(false);
        return;
      }

      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.detail || "Search failed");
      }

      if (data.hunter_key_stats?.length) {
        window.ContactForgeKeys?.updateKeyStatsFromResponse(
          data.hunter_key_stats,
          data.active_key_index
        );
      }

      const fetched = Array.isArray(data.contacts) ? data.contacts : [];
      latestContacts = latestContacts.concat(fetched);
      entry.status = "done";
      entry.count = fetched.length;
      entry.detail = data.domain ? `${data.domain} (${fetched.length} contacts)` : `${fetched.length} contacts`;
    } catch (err) {
      entry.status = "error";
      entry.count = 0;
      entry.detail = err.message || "Failed";
    }

    processed += 1;
    renderBulkBreakdown();
    renderSummary({
      company_name: `Bulk Excel (${processed} / ${companies.length} companies)`,
      message: bulkAbortRequested
        ? "Stopped early. You can download the contacts collected so far."
        : `Collected ${latestContacts.length} contacts across ${processed} companies.`,
      contacts: latestContacts,
      domain: `${processed}/${companies.length} done`,
      website: null,
    });
    renderRows(latestContacts);
  }

  setBulkRunningState(false);
  updateBulkProgress(
    processed,
    companies.length,
    bulkAbortRequested
      ? `Stopped at ${processed} / ${companies.length} companies · ${latestContacts.length} contacts found`
      : `Completed ${processed} / ${companies.length} companies · ${latestContacts.length} contacts found`
  );
  window.ContactForgeKeys?.checkAllKeys?.({ silent: true });

  if (!latestContacts.length) {
    showStatus("No contacts found for the companies in this file.", "error");
  }
}

async function handleExcelFileUpload(file) {
  if (!file) return;
  hideStatus();
  hideCandidates();

  const formData = new FormData();
  formData.append("file", file);

  showStatus(`Reading "${file.name}"…`, "loading");

  try {
    const res = await fetch("/api/parse-excel", {
      method: "POST",
      credentials: "same-origin",
      body: formData,
    });
    if (handleUnauthorized(res)) return;
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.detail || "Could not parse uploaded file");
    }

    bulkParsedData = data;
    hideStatus();

    const dropzone = document.getElementById("excel-dropzone");
    const configCard = document.getElementById("bulk-config-card");
    const filenameEl = document.getElementById("bulk-filename");
    const companyColSel = document.getElementById("excel-company-col");
    const domainColSel = document.getElementById("excel-domain-col");
    const progressWrap = document.getElementById("bulk-progress-wrap");

    if (dropzone) dropzone.hidden = true;
    if (configCard) configCard.hidden = false;
    if (progressWrap) progressWrap.hidden = true;
    if (filenameEl) filenameEl.textContent = data.filename || file.name;

    if (companyColSel) {
      companyColSel.innerHTML = (data.columns || [])
        .map((c) => `<option value="${escapeHtml(c)}">${escapeHtml(c)}</option>`)
        .join("");
      if (data.company_column) companyColSel.value = data.company_column;
    }

    if (domainColSel) {
      domainColSel.innerHTML =
        `<option value="">(None — auto-resolve)</option>` +
        (data.columns || [])
          .map((c) => `<option value="${escapeHtml(c)}">${escapeHtml(c)}</option>`)
          .join("");
      if (data.domain_column) domainColSel.value = data.domain_column;
    }

    updateBulkCompanyCount();
    await startBulkFetch();
  } catch (err) {
    showStatus(err.message || "Failed to read Excel file.", "error");
  }
}

function initBulkUpload() {
  const modeTabs = document.querySelectorAll(".mode-tab");
  const singleForm = document.getElementById("search-form");
  const bulkPanel = document.getElementById("bulk-upload-panel");
  const dropzone = document.getElementById("excel-dropzone");
  const fileInput = document.getElementById("excel-file-input");
  const sampleBtn = document.getElementById("download-sample-btn");
  const changeFileBtn = document.getElementById("bulk-change-file");
  const companyColSel = document.getElementById("excel-company-col");
  const domainColSel = document.getElementById("excel-domain-col");
  const startBtn = document.getElementById("bulk-start-btn");
  const stopBtn = document.getElementById("bulk-stop-btn");
  const configCard = document.getElementById("bulk-config-card");

  modeTabs.forEach((tab) => {
    tab.addEventListener("click", () => {
      const mode = tab.getAttribute("data-mode");
      modeTabs.forEach((t) => {
        const active = t === tab;
        t.classList.toggle("active", active);
        t.setAttribute("aria-selected", active ? "true" : "false");
      });
      const jobsPanel = document.getElementById("jobs-intel-panel");
      const placementsPanel = document.getElementById("placements-intel-panel");
      if (singleForm) singleForm.hidden = mode !== "single";
      if (bulkPanel) bulkPanel.hidden = mode !== "bulk";
      if (jobsPanel) jobsPanel.hidden = mode !== "jobs";
      if (placementsPanel) placementsPanel.hidden = mode !== "placements";

      const isContactMode = mode === "single" || mode === "bulk";
      if (!isContactMode) {
        hideCandidates();
        hideStatus();
        if (summaryEl) summaryEl.hidden = true;
        if (resultsEl) resultsEl.hidden = true;
        const breakdown = document.getElementById("bulk-breakdown");
        if (breakdown) breakdown.hidden = true;
      } else {
        if (mode === "bulk") hideCandidates();
        const breakdown = document.getElementById("bulk-breakdown");
        if (breakdown && mode === "single") breakdown.hidden = true;
        if (breakdown && mode === "bulk" && bulkBreakdownItems.length) breakdown.hidden = false;
      }

      if (mode === "jobs") {
        loadIntelligenceStats();
        loadIntelligenceJobs();
        if (!intelJobsAutoScanned && !intelJobsScanning) {
          intelJobsAutoScanned = true;
          scanIntelligenceJobs();
        }
      } else if (mode === "placements") {
        loadIntelligenceStats();
        loadPlacementCompanies();
        if (!intelPlacementsAutoScanned && !intelPlacementsScanning) {
          intelPlacementsAutoScanned = true;
          scanPlacementCompanies();
        }
      }
    });
  });

  if (sampleBtn) {
    sampleBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      const csv = "Company Name,Domain\nStripe,stripe.com\nNotion,notion.so\nLinear,linear.app\n";
      const blob = new Blob([csv], { type: "text/csv;charset=utf-8;" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "sample_companies.csv";
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    });
  }

  if (dropzone && fileInput) {
    dropzone.addEventListener("click", () => fileInput.click());
    dropzone.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        fileInput.click();
      }
    });
    dropzone.addEventListener("dragover", (e) => {
      e.preventDefault();
      dropzone.classList.add("dragover");
    });
    dropzone.addEventListener("dragleave", () => {
      dropzone.classList.remove("dragover");
    });
    dropzone.addEventListener("drop", (e) => {
      e.preventDefault();
      dropzone.classList.remove("dragover");
      const file = e.dataTransfer?.files?.[0];
      if (file) handleExcelFileUpload(file);
    });
    fileInput.addEventListener("change", () => {
      const file = fileInput.files?.[0];
      if (file) handleExcelFileUpload(file);
      fileInput.value = "";
    });
  }

  if (changeFileBtn && dropzone && configCard) {
    changeFileBtn.addEventListener("click", () => {
      if (bulkRunning) return;
      configCard.hidden = true;
      dropzone.hidden = false;
      bulkParsedData = null;
    });
  }

  if (companyColSel) companyColSel.addEventListener("change", updateBulkCompanyCount);
  if (domainColSel) domainColSel.addEventListener("change", updateBulkCompanyCount);
  if (startBtn) startBtn.addEventListener("click", startBulkFetch);
  if (stopBtn) {
    stopBtn.addEventListener("click", () => {
      bulkAbortRequested = true;
    });
  }
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", initApp);
} else {
  initApp();
}


// ---------------------------------------------------------------------------
// Job & Placement Intelligence Modules
// ---------------------------------------------------------------------------

function switchToSingleCompanySearch(companyName, domain) {
  const singleTab = document.querySelector('.mode-tab[data-mode="single"]');
  if (singleTab) singleTab.click();
  if (companyInput) companyInput.value = companyName || "";
  fetchHRContactsForCompany(companyName, domain || null);
}

async function loadIntelligenceStats() {
  try {
    const res = await fetch("/api/intelligence/stats", { credentials: "same-origin" });
    if (handleUnauthorized(res) || !res.ok) return;
    const data = await res.json();
    const jTotal = document.getElementById("kpi-jobs-total");
    const jEmails = document.getElementById("kpi-jobs-emails");
    const pCount = document.getElementById("kpi-placements-count");
    const tabJobs = document.getElementById("tab-jobs-count");
    const tabPlacements = document.getElementById("tab-placements-count");
    if (jTotal) jTotal.textContent = String(data.jobs_total ?? 0);
    if (jEmails) jEmails.textContent = String(data.jobs_with_email ?? 0);
    if (pCount) pCount.textContent = String(data.placement_companies_total ?? 0);
    if (tabJobs) {
      tabJobs.textContent = String(data.jobs_total ?? 0);
      tabJobs.hidden = !(data.jobs_total > 0);
    }
    if (tabPlacements) {
      tabPlacements.textContent = String(data.placement_companies_total ?? 0);
      tabPlacements.hidden = !(data.placement_companies_total > 0);
    }
  } catch (_) {}
}

function renderIntelJobs(jobs) {
  const listEl = document.getElementById("intel-jobs-list");
  const emptyEl = document.getElementById("intel-jobs-empty");
  if (!listEl || !emptyEl) return;

  if (!jobs.length) {
    listEl.innerHTML = "";
    emptyEl.hidden = false;
    return;
  }

  emptyEl.hidden = true;
  listEl.innerHTML = jobs
    .map((j) => {
      const priority = j.email_priority || "none";
      const priorityLabel =
        priority === "poster"
          ? "Priority 1: Poster Email"
          : priority === "hr"
            ? "Priority 2: HR Email"
            : priority === "recruitment"
              ? "Priority 3: Recruitment Email"
              : "No Email Yet";
      const priorityCls = priority !== "none" ? `priority-${priority}` : "";
      const emailHtml = j.best_contact_email
        ? `<a href="mailto:${escapeHtml(j.best_contact_email)}">${escapeHtml(j.best_contact_email)}</a>`
        : `<span style="color: var(--ink-soft);">Not found yet</span>`;
      const skillsHtml = (j.skills || [])
        .slice(0, 8)
        .map((s) => `<span class="skill-pill">${escapeHtml(s)}</span>`)
        .join("");

      const platformName = j.source_platform || "Web";
      const platSlug = platformName.toLowerCase();
      const platClass = platSlug.includes("linkedin")
        ? "plat-linkedin"
        : platSlug.includes("naukri")
          ? "plat-naukri"
          : platSlug.includes("greenhouse")
            ? "plat-greenhouse"
            : platSlug.includes("lever")
              ? "plat-lever"
              : "";
      const initial = ((j.company_name || "?").trim()[0] || "?").toUpperCase();
      const postedLabel = j.posted_date || (j.discovered_at ? j.discovered_at.slice(0, 10) : "Today");

      const detailItems = [
        { label: "Platform", value: platformName },
        { label: "Role", value: j.job_title || "—" },
        { label: "Type", value: j.employment_type || "Full-time" },
        { label: "Salary / Stipend", value: j.salary || "Not disclosed" },
        { label: "Experience", value: j.experience || "Fresher / 0-2 years" },
        { label: "Location", value: j.location || "India" },
        { label: "Qualification", value: j.qualification || "B.Tech / Graduate" },
        { label: "Posted Date", value: postedLabel },
        { label: "Deadline", value: j.application_deadline || "Open / Not specified" },
      ];
      if (j.poster_name) {
        detailItems.push({ label: "Job Poster", value: j.poster_name });
      }

      return `
        <article class="job-intel-card">
          <div class="job-intel-top">
            <div class="job-card-header-left">
              <div class="job-company-avatar" aria-hidden="true">${escapeHtml(initial)}</div>
              <div>
                <h4 class="job-intel-title">${escapeHtml(j.job_title)}</h4>
                <p class="job-intel-company">${escapeHtml(j.company_name)}${j.company_domain ? ` · ${escapeHtml(j.company_domain)}` : ""}</p>
              </div>
            </div>
            <div class="job-intel-badges">
              <span class="intel-badge intel-platform-badge ${platClass}">${escapeHtml(platformName)}</span>
              ${j.is_today ? `<span class="intel-badge priority-poster">Posted Today</span>` : ""}
              <span class="intel-badge">${escapeHtml(j.employment_type === "Internship" ? "Internship" : "Fresher Eligible")}</span>
              <span class="intel-badge ${priorityCls}">${escapeHtml(priorityLabel)}</span>
            </div>
          </div>
          <div class="job-details-grid">
            ${detailItems
              .map(
                (d) => `
              <div class="job-detail-item">
                <span class="job-detail-label">${escapeHtml(d.label)}</span>
                <span class="job-detail-value">${escapeHtml(d.value)}</span>
              </div>
            `
              )
              .join("")}
          </div>
          ${j.job_description ? `<p class="job-intel-desc">${escapeHtml(j.job_description)}</p>` : ""}
          ${skillsHtml ? `<div class="job-intel-skills">${skillsHtml}</div>` : ""}
          <div class="job-intel-footer">
            <div class="job-email-box ${j.best_contact_email ? "has-email" : ""}">
              <strong>Contact:</strong> ${emailHtml}
              ${j.email_source ? `<span class="intel-badge">${escapeHtml(j.email_source)}</span>` : ""}
            </div>
            <div class="job-intel-actions">
              <button type="button" class="btn-secondary btn-sm btn-enrich-job" data-job-id="${j.id}">
                ${j.best_contact_email ? "Re-check Email" : "Discover Email"}
              </button>
              <button type="button" class="btn-secondary btn-sm btn-find-hr-company" data-company="${escapeHtml(j.company_name)}" data-domain="${escapeHtml(j.company_domain || "")}">
                Find All HR Contacts
              </button>
              <a href="${escapeHtml(j.posting_url)}" target="_blank" rel="noopener" class="btn-intel-link">View Job ↗</a>
            </div>
          </div>
        </article>
      `;
    })
    .join("");

  listEl.querySelectorAll(".btn-enrich-job").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const jobId = btn.getAttribute("data-job-id");
      if (!jobId) return;
      btn.disabled = true;
      btn.textContent = "Checking…";
      await window.ContactForgeKeys?.whenReady?.();
      const store = window.ContactForgeKeys?.loadKeyStore() || { keys: [] };
      try {
        const res = await fetch(`/api/intelligence/jobs/${jobId}/enrich-email`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          credentials: "same-origin",
          body: JSON.stringify({
            hunter_api_keys: window.ContactForgeKeys?.getKeyList(store) || [],
            active_key_index: window.ContactForgeKeys?.getActiveKeyIndex(store) || 0,
            key_states: window.ContactForgeKeys?.getKeyStatesForRequest(store) || [],
          }),
        });
        if (handleUnauthorized(res)) return;
        await loadIntelligenceStats();
        await loadIntelligenceJobs();
      } catch (_) {
        btn.disabled = false;
        btn.textContent = "Discover Email";
      }
    });
  });

  listEl.querySelectorAll(".btn-find-hr-company").forEach((btn) => {
    btn.addEventListener("click", () => {
      const company = btn.getAttribute("data-company") || "";
      const domain = btn.getAttribute("data-domain") || "";
      if (company) switchToSingleCompanySearch(company, domain);
    });
  });
}

async function loadIntelligenceJobs() {
  const q = document.getElementById("intel-jobs-search")?.value.trim() || "";
  const hasEmail = Boolean(document.getElementById("intel-filter-has-email")?.checked);
  const postedToday = Boolean(document.getElementById("intel-filter-today")?.checked);
  const jobType = document.getElementById("intel-filter-job-type")?.value || "all";
  const params = new URLSearchParams();
  if (q) params.set("q", q);
  if (hasEmail) params.set("has_email", "true");
  if (postedToday) params.set("posted_today", "true");
  if (jobType) params.set("job_type", jobType);

  const exportLink = document.getElementById("intel-export-jobs-btn");
  if (exportLink) exportLink.href = `/api/intelligence/jobs/export?${params.toString()}`;

  try {
    const res = await fetch(`/api/intelligence/jobs?${params.toString()}`, { credentials: "same-origin" });
    if (handleUnauthorized(res) || !res.ok) return;
    const data = await res.json();
    renderIntelJobs(data.jobs || []);
  } catch (_) {}
}

async function scanIntelligenceJobs() {
  if (intelJobsScanning) return;
  intelJobsScanning = true;
  const btn = document.getElementById("intel-scan-jobs-btn");
  const lbl = btn?.querySelector(".btn-label");
  const spn = btn?.querySelector(".btn-spinner");
  const role = document.getElementById("intel-job-role")?.value || "";
  const location = document.getElementById("intel-job-location")?.value.trim() || "India";
  const maxJobs = Number(document.getElementById("intel-job-limit")?.value) || 25;
  const jobType = document.getElementById("intel-filter-job-type")?.value || "all";

  if (btn) btn.disabled = true;
  if (lbl) lbl.textContent = "Scanning today's fresher jobs & internships…";
  if (spn) spn.hidden = false;
  showStatus("Fetching today's fresher jobs & internships in India and discovering HR/poster emails…", "loading");

  await window.ContactForgeKeys?.whenReady?.();
  const store = window.ContactForgeKeys?.loadKeyStore() || { keys: [] };

  try {
    const res = await fetch("/api/intelligence/jobs/scan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify({
        role,
        location,
        job_type: jobType,
        max_jobs: maxJobs,
        enrich_emails: true,
        hunter_api_keys: window.ContactForgeKeys?.getKeyList(store) || [],
        active_key_index: window.ContactForgeKeys?.getActiveKeyIndex(store) || 0,
        key_states: window.ContactForgeKeys?.getKeyStatesForRequest(store) || [],
      }),
    });
    if (handleUnauthorized(res)) return;
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(formatApiError(data, "Job discovery failed"));

    if (data.items_found > 0) {
      showStatus(data.summary || "Fresher & internship discovery completed.", "loading");
    } else {
      showStatus("Showing saved open fresher & internship jobs (no additional new postings from this scan).", "loading");
    }
    await loadIntelligenceStats();
    await loadIntelligenceJobs();
  } catch (err) {
    showStatus(err.message || "Job discovery failed.", "error");
  } finally {
    intelJobsScanning = false;
    if (btn) btn.disabled = false;
    if (lbl) lbl.textContent = "Discover Fresher Jobs & Internships";
    if (spn) spn.hidden = true;
  }
}

function renderPlacementCompanies(companies) {
  const body = document.getElementById("intel-placements-body");
  const emptyEl = document.getElementById("intel-placements-empty");
  const badge = document.getElementById("placements-total-badge");
  if (badge) badge.textContent = String(companies.length);
  if (!body || !emptyEl) return;

  if (!companies.length) {
    body.innerHTML = "";
    emptyEl.hidden = false;
    return;
  }

  emptyEl.hidden = true;
  body.innerHTML = companies
    .map(
      (c) => `
      <tr>
        <td><strong>${escapeHtml(c.company_name)}</strong></td>
        <td>${escapeHtml(c.mention_count ?? 1)}</td>
        <td>${escapeHtml(c.source_platform || "Web")}</td>
        <td><a href="${escapeHtml(c.source_url)}" target="_blank" rel="noopener">Verify Post ↗</a></td>
        <td>${escapeHtml((c.first_discovered_at || "").slice(0, 10))}</td>
        <td>
          <button type="button" class="btn-secondary btn-sm btn-placement-hr" data-company="${escapeHtml(c.company_name)}">
            Find HR Contacts
          </button>
        </td>
      </tr>
    `
    )
    .join("");

  body.querySelectorAll(".btn-placement-hr").forEach((btn) => {
    btn.addEventListener("click", () => {
      const company = btn.getAttribute("data-company") || "";
      if (company) switchToSingleCompanySearch(company, null);
    });
  });
}

async function loadPlacementCompanies() {
  const q = document.getElementById("intel-placements-search")?.value.trim() || "";
  const params = new URLSearchParams();
  if (q) params.set("q", q);
  try {
    const res = await fetch(`/api/intelligence/placements?${params.toString()}`, { credentials: "same-origin" });
    if (handleUnauthorized(res) || !res.ok) return;
    const data = await res.json();
    renderPlacementCompanies(data.companies || []);
  } catch (_) {}
}

async function scanPlacementCompanies() {
  if (intelPlacementsScanning) return;
  intelPlacementsScanning = true;
  const btn = document.getElementById("intel-scan-placements-btn");
  const lbl = btn?.querySelector(".btn-label");
  const spn = btn?.querySelector(".btn-spinner");
  const focusQuery = document.getElementById("intel-placement-query")?.value.trim() || "";
  const maxResults = Number(document.getElementById("intel-placement-limit")?.value) || 20;

  if (btn) btn.disabled = true;
  if (lbl) lbl.textContent = "Scanning announcements…";
  if (spn) spn.hidden = false;
  showStatus("Fetching company names from LinkedIn student placement posts from the past 1 week…", "loading");

  try {
    const res = await fetch("/api/intelligence/placements/scan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify({ focus_query: focusQuery, max_results: maxResults }),
    });
    if (handleUnauthorized(res)) return;
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(formatApiError(data, "Placement discovery failed"));

    if (data.items_found > 0) {
      showStatus(data.summary || "Placement discovery completed.", "loading");
    } else {
      showStatus("Showing saved placement companies (no additional new mentions from this scan).", "loading");
    }
    await loadIntelligenceStats();
    await loadPlacementCompanies();
  } catch (err) {
    showStatus(err.message || "Placement discovery failed.", "error");
  } finally {
    intelPlacementsScanning = false;
    if (btn) btn.disabled = false;
    if (lbl) lbl.textContent = "Discover Placement Companies";
    if (spn) spn.hidden = true;
  }
}

function initIntelligenceModules() {
  const scanJobsBtn = document.getElementById("intel-scan-jobs-btn");
  const jobsSearch = document.getElementById("intel-jobs-search");
  const hasEmailCheck = document.getElementById("intel-filter-has-email");
  const todayCheck = document.getElementById("intel-filter-today");
  const jobTypeSel = document.getElementById("intel-filter-job-type");

  const scanPlacementsBtn = document.getElementById("intel-scan-placements-btn");
  const placementsSearch = document.getElementById("intel-placements-search");

  if (scanJobsBtn) scanJobsBtn.addEventListener("click", scanIntelligenceJobs);
  if (jobsSearch) jobsSearch.addEventListener("input", loadIntelligenceJobs);
  if (hasEmailCheck) hasEmailCheck.addEventListener("change", loadIntelligenceJobs);
  if (todayCheck) todayCheck.addEventListener("change", loadIntelligenceJobs);
  if (jobTypeSel) jobTypeSel.addEventListener("change", loadIntelligenceJobs);

  if (scanPlacementsBtn) scanPlacementsBtn.addEventListener("click", scanPlacementCompanies);
  if (placementsSearch) placementsSearch.addEventListener("input", loadPlacementCompanies);
}
