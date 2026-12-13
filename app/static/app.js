(() => {
  const PAGE_SIZE = 50;

  // ── Home Page (PDF Resume Upload) Logic ──
  const uploadForm = document.getElementById("upload-form");
  if (uploadForm) {
    const resumeInput = document.getElementById("resume-input");
    const dropzone = document.getElementById("dropzone");
    const fileLabel = document.getElementById("file-label");
    const fileMeta = document.getElementById("file-meta");
    const uploadBtn = document.getElementById("upload-btn");
    const loaderPanel = document.getElementById("loader-panel");
    const loaderStatus = document.getElementById("loader-status-text");
    const loaderCount = document.getElementById("loader-count");
    const loaderProgress = document.getElementById("loader-progress");
    const loaderPlatforms = document.getElementById("loader-platforms");
    const loaderElapsed = document.getElementById("loader-elapsed");
    const errorBanner = document.getElementById("error-banner");

    let selectedFile = null;
    let pollTimer = null;

    function stopLoader() {
      if (pollTimer) {
        clearTimeout(pollTimer);
        pollTimer = null;
      }
      loaderPanel.hidden = true;
      uploadBtn.disabled = !selectedFile;
      uploadBtn.textContent = "Find Best Matches";
    }

    function showError(msg) {
      stopLoader();
      errorBanner.textContent = msg;
      errorBanner.hidden = false;
    }

    function setSelectedFile(file) {
      errorBanner.hidden = true;
      if (!file) {
        selectedFile = null;
        dropzone.classList.remove("has-file");
        fileLabel.textContent = "Choose a PDF resume or drop it here";
        fileMeta.textContent = "PDF format only · max 10 MB";
        uploadBtn.disabled = true;
        return;
      }
      const isPdf =
        file.name.toLowerCase().endsWith(".pdf") ||
        file.type === "application/pdf";
      if (!isPdf) {
        selectedFile = null;
        dropzone.classList.remove("has-file");
        uploadBtn.disabled = true;
        showError("Only PDF resumes (.pdf) are supported.");
        return;
      }
      selectedFile = file;
      dropzone.classList.add("has-file");
      fileLabel.textContent = file.name;
      const kb = Math.max(1, Math.round(file.size / 1024));
      fileMeta.textContent = `${kb} KB · Ready to extract skills & experience`;
      uploadBtn.disabled = false;
    }

    resumeInput.addEventListener("change", () => {
      setSelectedFile(resumeInput.files && resumeInput.files[0]);
    });

    ["dragenter", "dragover"].forEach((evt) => {
      dropzone.addEventListener(evt, (e) => {
        e.preventDefault();
        dropzone.classList.add("is-dragover");
      });
    });

    ["dragleave", "drop"].forEach((evt) => {
      dropzone.addEventListener(evt, (e) => {
        e.preventDefault();
        dropzone.classList.remove("is-dragover");
      });
    });

    dropzone.addEventListener("drop", (e) => {
      const file = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
      if (file) {
        setSelectedFile(file);
      }
    });

    async function pollJob(jobId, profile) {
      try {
        const res = await fetch(`/api/search/${encodeURIComponent(jobId)}?include_results=false`);
        if (!res.ok) {
          throw new Error("Could not fetch matching progress.");
        }
        const data = await res.json();

        const count = data.result_count || 0;
        const limit = data.target_limit || 500;
        const pDone = data.platforms_done || 0;
        const pTotal = data.platforms_total || 3;
        const pct = Math.max(
          12,
          Math.min(98, Math.round(Math.max((count / limit) * 100, (pDone / pTotal) * 100)))
        );

        const expText = profile ? `${profile.experience_display} exp` : "";
        loaderCount.textContent = `${count} / ${limit}`;
        loaderProgress.style.width = `${pct}%`;
        loaderStatus.textContent =
          data.active_platform && data.active_platform !== "Completed"
            ? `Searching ${data.active_platform} for active jobs (past 1 week)…`
            : "Ranking active job matches…";
        loaderPlatforms.textContent = expText
          ? `${expText} · ${pDone} of ${pTotal} platforms checked`
          : `${pDone} of ${pTotal} platforms checked`;
        loaderElapsed.textContent = `${(data.elapsed_seconds || 0).toFixed(1)}s`;

        if (data.status === "done") {
          loaderProgress.style.width = "100%";
          stopLoader();
          window.location.href = `/results?job=${encodeURIComponent(jobId)}`;
          return;
        }
        if (data.status === "error") {
          showError(data.error || "Scraping failed. Please try again.");
          return;
        }

        pollTimer = setTimeout(() => pollJob(jobId, profile), 700);
      } catch (err) {
        showError(err.message || "Network error while checking progress.");
      }
    }

    uploadForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!selectedFile) {
        showError("Please choose a PDF resume first.");
        return;
      }

      errorBanner.hidden = true;
      uploadBtn.disabled = true;
      uploadBtn.textContent = "Analyzing & Searching…";
      loaderPanel.hidden = false;
      loaderCount.textContent = "0 / 500";
      loaderProgress.style.width = "10%";
      loaderStatus.textContent = "Parsing PDF resume & calculating total experience…";
      loaderPlatforms.textContent = "Preparing LinkedIn, Indeed, Workday, Glassdoor, X, Reddit";
      loaderElapsed.textContent = "0.0s";

      try {
        const formData = new FormData();
        formData.append("file", selectedFile);

        const res = await fetch("/api/upload-resume", {
          method: "POST",
          body: formData,
        });
        const data = await res.json();
        if (!res.ok) {
          throw new Error(data.detail || "Unable to parse resume PDF.");
        }
        if (data.status === "done" && Array.isArray(data.results)) {
          try {
            sessionStorage.setItem(`reach_job_${data.job_id}`, JSON.stringify(data));
          } catch {
            // ignore storage quota errors
          }
          loaderProgress.style.width = "100%";
          stopLoader();
          window.location.href = `/results?job=${encodeURIComponent(data.job_id)}`;
          return;
        }
        pollJob(data.job_id, data.resume_profile);
      } catch (err) {
        showError(err.message || "Could not process resume PDF.");
      }
    });
  }

  // ── Results Page Logic ──
  const resultsContent = document.getElementById("results-content");
  if (resultsContent) {
    const params = new URLSearchParams(window.location.search);
    const jobId = params.get("job");

    const resultsLoader = document.getElementById("results-loader");
    const resultsLoaderText = document.getElementById("results-loader-text");
    const resultsLoaderCount = document.getElementById("results-loader-count");
    const resultsLoaderProgress = document.getElementById("results-loader-progress");
    const resultsError = document.getElementById("results-error");

    const resumeCard = document.getElementById("resume-card");
    const resumeExpHeading = document.getElementById("resume-exp-heading");
    const resumeFilename = document.getElementById("resume-filename");
    const resumeRanges = document.getElementById("resume-ranges");
    const resumeSkills = document.getElementById("resume-skills");

    const titleEl = document.getElementById("results-query-title");
    const subtitleEl = document.getElementById("results-subtitle");
    const filterInput = document.getElementById("filter-input");
    const toggleAllBtn = document.getElementById("toggle-all-btn");
    const platformTabs = document.getElementById("platform-tabs");
    const coverageSummary = document.getElementById("coverage-summary");
    const coverageGrid = document.getElementById("coverage-grid");
    const connectBanner = document.getElementById("connect-banner");
    const connectHint = document.getElementById("connect-hint");
    const rerunLiveBtn = document.getElementById("rerun-live-btn");
    const resultsList = document.getElementById("results-list");
    const paginationBar = document.getElementById("pagination-bar");
    const paginationInfo = document.getElementById("pagination-info");
    const prevBtn = document.getElementById("prev-page-btn");
    const nextBtn = document.getElementById("next-page-btn");
    const exportCsvBtn = document.getElementById("export-csv-btn");
    const exportJsonBtn = document.getElementById("export-json-btn");

    let allResults = [];
    let platformsMeta = [];
    let activePlatform = "all";
    let textFilter = "";
    let currentPage = 1;
    let showAll = false;

    function escapeHtml(str) {
      return String(str || "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    }

    function renderResumeProfile(profile) {
      if (!profile) return;
      resumeCard.hidden = false;
      const roleText = (profile.role_hints && profile.role_hints.length)
        ? ` · ${profile.role_hints[0]}`
        : "";
      resumeExpHeading.textContent =
        `Total Experience: ${profile.experience_display} (${profile.total_years} yrs · ${profile.experience_level})${roleText}`;
      resumeFilename.textContent = profile.filename || "resume.pdf";

      if (profile.date_ranges && profile.date_ranges.length) {
        resumeRanges.textContent = `Work periods detected: ${profile.date_ranges.join(" · ")}`;
      } else if (profile.stated_years) {
        resumeRanges.textContent = `Stated experience detected: ${profile.stated_years} years`;
      } else {
        resumeRanges.textContent = "No dated work blocks detected; matched by skills and entry-level roles.";
      }

      const skills = profile.skills || [];
      resumeSkills.innerHTML = skills.length
        ? skills.map((s) => `<span class="skill-pill">${escapeHtml(s)}</span>`).join("")
        : `<span class="skill-pill">General Profile</span>`;
    }

    function getFiltered() {
      const q = textFilter.trim().toLowerCase();
      return allResults.filter((item) => {
        if (activePlatform !== "all" && item.platform !== activePlatform) {
          return false;
        }
        if (!q) return true;
        const hay = `${item.title || ""} ${item.snippet || ""} ${item.url || ""} ${item.author || ""} ${(item.matched_skills || []).join(" ")}`.toLowerCase();
        return hay.includes(q);
      });
    }

    function renderResults() {
      const filtered = getFiltered();
      const total = filtered.length;

      if (total === 0) {
        resultsList.innerHTML = `<div class="empty-state">No active job openings found within the past 1 week for this filter.</div>`;
        paginationBar.hidden = true;
        return;
      }

      const pageItems = showAll
        ? filtered
        : filtered.slice((currentPage - 1) * PAGE_SIZE, currentPage * PAGE_SIZE);

      resultsList.innerHTML = pageItems
        .map((item) => {
          const safeUrl = item.url ? escapeHtml(item.url) : "";
          const safeTitle = escapeHtml(item.title || "Untitled");
          const safePlatform = escapeHtml(item.platform_label || item.platform);
          const safeBackend = escapeHtml(item.backend || "");
          const safeAuthor = item.author ? `<span>${escapeHtml(item.author)}</span>` : "";
          const safeDate = item.published_at ? `<span>${escapeHtml(String(item.published_at).slice(0, 10))}</span>` : "";
          const safeSnippet = item.snippet ? `<p class="result-snippet">${escapeHtml(item.snippet)}</p>` : "";
          const numStr = String(item.index || "").padStart(3, "0");
          const matched = item.matched_skills || [];
          const scoreBadge = item.match_score > 0
            ? `<span class="result-num">Score ${Math.min(100, item.match_score)}/100</span>`
            : "";
          const llmReasonHtml = item.llm_reason
            ? `<p class="llm-reason"><strong>Why it fits:</strong> ${escapeHtml(item.llm_reason)}</p>`
            : "";
          const matchedHtml = matched.length
            ? `<div class="matched-skills-line"><span>Matches:</span>${matched
                .map((s) => `<span class="matched-skill-tag">${escapeHtml(s)}</span>`)
                .join("")}</div>`
            : "";

          const titleNode = safeUrl
            ? `<a class="result-title" href="${safeUrl}" target="_blank" rel="noopener noreferrer">${safeTitle}</a>`
            : `<span class="result-title">${safeTitle}</span>`;

          const urlNode = safeUrl ? `<span class="result-url">${safeUrl}</span>` : "";

          return `
            <article class="result-card">
              <div class="result-meta-row">
                <span class="result-num">#${numStr}</span>
                <span class="result-badge">${safePlatform}</span>
                ${scoreBadge}
                ${safeBackend ? `<span>${safeBackend}</span>` : ""}
                ${safeAuthor}
                ${safeDate}
              </div>
              ${titleNode}
              ${urlNode}
              ${llmReasonHtml}
              ${safeSnippet}
              ${matchedHtml}
            </article>
          `;
        })
        .join("");

      if (showAll || total <= PAGE_SIZE) {
        paginationBar.hidden = total <= PAGE_SIZE;
        paginationInfo.textContent = `Showing all ${total} matching results`;
        prevBtn.hidden = true;
        nextBtn.hidden = true;
      } else {
        const totalPages = Math.ceil(total / PAGE_SIZE);
        const start = (currentPage - 1) * PAGE_SIZE + 1;
        const end = Math.min(total, currentPage * PAGE_SIZE);
        paginationBar.hidden = false;
        paginationInfo.textContent = `Showing ${start}–${end} of ${total} results (Page ${currentPage} of ${totalPages})`;
        prevBtn.hidden = false;
        nextBtn.hidden = false;
        prevBtn.disabled = currentPage <= 1;
        nextBtn.disabled = currentPage >= totalPages;
      }
    }

    function renderPlatformTabs() {
      const counts = {};
      for (const item of allResults) {
        counts[item.platform] = (counts[item.platform] || 0) + 1;
      }

      const chips = [
        { key: "all", label: "All platforms", count: allResults.length },
        ...platformsMeta
          .filter((p) => (counts[p.platform] || 0) > 0)
          .map((p) => ({
            key: p.platform,
            label: p.label,
            count: counts[p.platform] || 0,
          })),
      ];

      platformTabs.innerHTML = chips
        .map(
          (c) => `
          <button
            type="button"
            class="platform-chip ${activePlatform === c.key ? "is-active" : ""}"
            data-platform="${escapeHtml(c.key)}"
          >
            <span>${escapeHtml(c.label)}</span>
            <span class="chip-count">${c.count}</span>
          </button>
        `
        )
        .join("");

      platformTabs.querySelectorAll(".platform-chip").forEach((btn) => {
        btn.addEventListener("click", () => {
          activePlatform = btn.dataset.platform || "all";
          currentPage = 1;
          renderPlatformTabs();
          renderResults();
        });
      });
    }

    function renderCoverage() {
      const contributing = platformsMeta.filter((p) => p.count > 0).length;
      coverageSummary.textContent = `Platform scrape breakdown (${contributing} of ${platformsMeta.length} channels returned results)`;
      coverageGrid.innerHTML = platformsMeta
        .map((p) => {
          const note = p.note ? ` · ${escapeHtml(p.note)}` : "";
          return `
            <div class="coverage-item">
              <span class="coverage-name">${escapeHtml(p.label)}</span>
              <span class="coverage-stat">${p.count} items · ${p.elapsed_ms}ms${note}</span>
            </div>
          `;
        })
        .join("");

      const needsAuth = platformsMeta.some((p) =>
        /login required|blocked/i.test(p.note || "")
      );
      if (connectBanner) {
        connectBanner.hidden = !needsAuth;
      }
    }

    document.querySelectorAll(".connect-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const platform = btn.dataset.connect;
        if (!platform) return;
        btn.disabled = true;
        const orig = btn.textContent;
        btn.textContent = "Opening…";
        try {
          const res = await fetch(`/api/connect/${encodeURIComponent(platform)}`, {
            method: "POST",
          });
          const data = await res.json();
          if (connectHint) {
            connectHint.textContent = data.message || "Sign in inside the opened browser window, then click Re-run Live Search.";
          }
          btn.textContent = "Browser Opened";
        } catch {
          btn.textContent = orig;
        } finally {
          btn.disabled = false;
        }
      });
    });

    if (rerunLiveBtn) {
      rerunLiveBtn.addEventListener("click", async () => {
        if (!jobId) return;
        rerunLiveBtn.disabled = true;
        rerunLiveBtn.textContent = "Re-running…";
        try {
          const res = await fetch(`/api/recheck/${encodeURIComponent(jobId)}`, {
            method: "POST",
          });
          const data = await res.json();
          if (res.ok && data.job_id) {
            window.location.href = `/results?job=${encodeURIComponent(data.job_id)}`;
            return;
          }
        } catch {
          // ignore
        }
        rerunLiveBtn.disabled = false;
        rerunLiveBtn.textContent = "Re-run Live Search";
      });
    }

    async function loadJob() {
      if (!jobId) {
        resultsError.textContent = "Missing job ID. Upload a PDF resume from the home page.";
        resultsError.hidden = false;
        return;
      }

      exportCsvBtn.href = `/api/search/${encodeURIComponent(jobId)}/export?format=csv`;
      exportJsonBtn.href = `/api/search/${encodeURIComponent(jobId)}/export?format=json`;

      try {
        let data = null;
        const res = await fetch(`/api/search/${encodeURIComponent(jobId)}?include_results=true`);
        if (res.ok) {
          data = await res.json();
        } else {
          try {
            const cached = sessionStorage.getItem(`reach_job_${jobId}`);
            if (cached) data = JSON.parse(cached);
          } catch {
            // ignore
          }
          if (!data) {
            throw new Error("Search job not found or expired.");
          }
        }

        if (data.status === "running") {
          resultsLoader.hidden = false;
          const count = data.result_count || 0;
          const limit = data.target_limit || 500;
          resultsLoaderText.textContent = `Searching ${data.active_platform || "platforms"} for active jobs (past 1 week)…`;
          resultsLoaderCount.textContent = `${count} / ${limit}`;
          resultsLoaderProgress.style.width = `${Math.max(10, Math.round((count / limit) * 100))}%`;
          setTimeout(loadJob, 800);
          return;
        }

        resultsLoader.hidden = true;

        if (data.status === "error") {
          resultsError.textContent = data.error || "Scraping failed.";
          resultsError.hidden = false;
          return;
        }

        allResults = data.results || [];
        platformsMeta = data.platforms || [];

        renderResumeProfile(data.resume_profile);

        const contributing = platformsMeta.filter((p) => p.count > 0).length;
        const days = data.window_days || 7;
        const dropped = data.filtered_old ? ` · ${data.filtered_old} closed/older items excluded` : "";
        const llmInfo = (data.llm_meta && data.llm_meta.used)
          ? ` · AI filtered (${data.llm_meta.rejected} weak fits hidden)`
          : "";
        titleEl.textContent = `Active Job Matches for “${data.query}”`;
        subtitleEl.textContent = `${allResults.length} active job openings from the past ${days} days across ${contributing} platforms in ${data.elapsed_seconds}s${llmInfo} (batch cap ${data.target_limit}${dropped}).`;

        renderPlatformTabs();
        renderCoverage();
        renderResults();
        resultsContent.hidden = false;
      } catch (err) {
        resultsLoader.hidden = true;
        resultsError.textContent = err.message || "Failed to load results.";
        resultsError.hidden = false;
      }
    }

    filterInput.addEventListener("input", () => {
      textFilter = filterInput.value;
      currentPage = 1;
      renderResults();
    });

    toggleAllBtn.addEventListener("click", () => {
      showAll = !showAll;
      toggleAllBtn.textContent = showAll ? "Paginate (50/page)" : "Show all";
      currentPage = 1;
      renderResults();
    });

    prevBtn.addEventListener("click", () => {
      if (currentPage > 1) {
        currentPage -= 1;
        renderResults();
        window.scrollTo({ top: 0, behavior: "smooth" });
      }
    });

    nextBtn.addEventListener("click", () => {
      const totalPages = Math.ceil(getFiltered().length / PAGE_SIZE);
      if (currentPage < totalPages) {
        currentPage += 1;
        renderResults();
        window.scrollTo({ top: 0, behavior: "smooth" });
      }
    });

    loadJob();
  }
})();
