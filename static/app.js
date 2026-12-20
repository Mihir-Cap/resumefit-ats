"use strict";

const state = {
  activeTab: "tab-single",
  analysis: null,
  extractedResumeText: "",
  selectedFile: null,
  tailoredJson: null,
  tailoredPlainText: "",
  coverLetterText: "",
  simSelections: new Map(), // key -> { keyword, action, lift, label }
};

const $ = (id) => document.getElementById(id);

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function showError(msg) {
  const el = $("global-error");
  el.textContent = `ERROR // ${msg}`;
  el.classList.add("show");
  el.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

function clearError() {
  const el = $("global-error");
  el.textContent = "";
  el.classList.remove("show");
}

function setLoading(btn, isLoading, loadingText, defaultHtml) {
  btn.disabled = isLoading;
  if (isLoading) {
    btn.innerHTML = `<span class="spinner" aria-hidden="true"></span><span>${escapeHtml(loadingText)}</span>`;
  } else {
    btn.innerHTML = defaultHtml;
  }
}

function bandClass(band) {
  if (band === "High") return "band-high";
  if (band === "Moderate") return "band-moderate";
  if (band === "Low to moderate") return "band-lowmod";
  return "band-low";
}

function scoreColor(score) {
  if (score >= 80) return "#4ade80";
  if (score >= 65) return "#93c5fd";
  if (score >= 45) return "#f0e442";
  return "#f87171";
}

function tierClass(tier) {
  if (tier === "High") return "tier-high";
  if (tier === "Medium") return "tier-med";
  return "tier-low";
}

function evidenceClass(ev) {
  if (ev === "Strong") return "ev-strong";
  if (ev === "Moderate") return "ev-moderate";
  return "ev-weak";
}

/* ---------------- Tabs & Keyboard Shortcuts ---------------- */
document.querySelectorAll(".nav-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    clearError();
    state.activeTab = btn.dataset.tab;
    document
      .querySelectorAll(".nav-btn")
      .forEach((b) => b.setAttribute("aria-selected", "false"));
    document
      .querySelectorAll(".tab-panel")
      .forEach((p) => p.classList.remove("active"));
    btn.setAttribute("aria-selected", "true");
    $(btn.dataset.tab).classList.add("active");
  });
});

document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
    if (state.activeTab === "tab-single") $("analyze-btn").click();
    else if (state.activeTab === "tab-compare") $("compare-btn").click();
    else if (state.activeTab === "tab-cover") $("cover-btn").click();
  }
});

/* ---------------- Character Counters ---------------- */
function bindCounter(textareaId, counterId, maxLen) {
  const ta = $(textareaId);
  const ct = $(counterId);
  ta.addEventListener("input", () => {
    ct.textContent = `${ta.value.length.toLocaleString()} / ${maxLen.toLocaleString()}`;
  });
}
bindCounter("jd-input", "jd-count", 30000);
bindCounter("resume-input", "resume-count", 30000);
bindCounter("extra-facts", "extra-count", 10000);

/* ---------------- Drag & Drop Upload ---------------- */
const dropzone = $("dropzone");
const fileInput = $("resume-file");
const clearFileBtn = $("clear-file-btn");

function handleSelectedFile(file) {
  if (!file) return;
  const ext = file.name.slice(file.name.lastIndexOf(".")).toLowerCase();
  if (![".pdf", ".docx", ".txt"].includes(ext)) {
    showError("Unsupported file type. Please upload PDF, DOCX, or TXT.");
    return;
  }
  if (file.size > 5 * 1024 * 1024) {
    showError("Selected file exceeds the 5 MB limit.");
    return;
  }
  clearError();
  state.selectedFile = file;
  $("dropzone-title").textContent = file.name;
  $("file-status").textContent = `${(file.size / 1024).toFixed(1)} KB loaded`;
  clearFileBtn.classList.remove("hidden");
}

dropzone.addEventListener("click", (e) => {
  if (e.target === clearFileBtn) return;
  fileInput.click();
});
dropzone.addEventListener("keydown", (e) => {
  if (e.key === "Enter" || e.key === " ") {
    e.preventDefault();
    fileInput.click();
  }
});
fileInput.addEventListener("change", () => {
  if (fileInput.files[0]) handleSelectedFile(fileInput.files[0]);
});
["dragenter", "dragover"].forEach((evt) => {
  dropzone.addEventListener(evt, (e) => {
    e.preventDefault();
    dropzone.classList.add("dragover");
  });
});
["dragleave", "drop"].forEach((evt) => {
  dropzone.addEventListener(evt, (e) => {
    e.preventDefault();
    dropzone.classList.remove("dragover");
  });
});
dropzone.addEventListener("drop", (e) => {
  const f = e.dataTransfer?.files?.[0];
  if (f) handleSelectedFile(f);
});
clearFileBtn.addEventListener("click", (e) => {
  e.stopPropagation();
  state.selectedFile = null;
  fileInput.value = "";
  $("dropzone-title").textContent = "Drop PDF / DOCX / TXT or click";
  $("file-status").textContent = "Max 5 MB · Text-based files only";
  clearFileBtn.classList.add("hidden");
});

/* ---------------- Paper View Toggle ---------------- */
$("toggle-paper-btn").addEventListener("click", () => {
  const box = $("tailored-preview");
  const isPaper = box.classList.toggle("paper-mode");
  $("toggle-paper-btn").textContent = isPaper ? "Dark View" : "Paper View";
});

/* ---------------- What-If Simulator Logic ---------------- */
function updateSimulatorTotals() {
  if (!state.analysis) return;
  const baseStrength =
    Number(state.analysis.strength_score ?? state.analysis.final_score) || 0;
  let totalLift = 0;
  state.simSelections.forEach((item) => {
    totalLift += Number(item.lift) || 0;
  });

  const projected = Math.min(99, Math.round(baseStrength + totalLift));
  const roundedLift = Math.round(totalLift * 10) / 10;

  $("sim-current").textContent = `${baseStrength}/100`;
  $("sim-projected").textContent = `${projected}/100`;

  const deltaEl = $("sim-delta");
  deltaEl.classList.remove("flat");
  if (roundedLift > 0) {
    deltaEl.textContent = `+${roundedLift.toFixed(1)} PTS`;
  } else {
    deltaEl.classList.add("flat");
    deltaEl.textContent = "+0.0 PTS";
  }

  const applyBtn = $("apply-sim-btn");
  const count = state.simSelections.size;
  applyBtn.disabled = count === 0;
  applyBtn.textContent =
    count > 0
      ? `Add ${count} Checked Skill${count > 1 ? "s" : ""} to Extra Facts`
      : "Add Checked Skills to Extra Facts";
}

$("apply-sim-btn").addEventListener("click", () => {
  if (state.simSelections.size === 0) return;
  const ta = $("extra-facts");
  const lines = [];
  state.simSelections.forEach((item) => {
    if (item.action === "upgrade") {
      lines.push(
        `- Proof of ${item.keyword} in my work/projects: [add 1 concrete task + metric]`,
      );
    } else {
      lines.push(
        `- Real experience with ${item.keyword}: [add where & how you used it]`,
      );
    }
  });
  const prefix = ta.value.trim() ? "\n" : "";
  ta.value = `${ta.value}${prefix}${lines.join("\n")}`;
  ta.dispatchEvent(new Event("input"));
  ta.focus();
  ta.scrollIntoView({ behavior: "smooth", block: "center" });
});

/* ---------------- Render Analysis Results ---------------- */
function renderAnalysis(data) {
  state.simSelections.clear();
  $("hero-idle").classList.add("hidden");
  $("hero-live").classList.remove("hidden");
  $("results-section").classList.remove("hidden");
  $("tailored-section").classList.add("hidden");

  const strength = Number(data.strength_score ?? data.final_score) || 0;
  const kwScore =
    Number(data.keyword_score ?? data.subscores?.keyword_match) || 0;
  const roadmap = data.target_roadmap || {};
  const targetScore = Number(roadmap.target_score) || 85;

  // Hero Telemetry
  $("telemetry-tag").textContent = "LIVE ATS SCORE";
  $("telemetry-status").textContent =
    `BAND: ${String(data.band || "").toUpperCase()}`;

  $("total-score").textContent = strength;
  const circumference = 2 * Math.PI * 42;
  const ring = $("score-ring");
  const col = scoreColor(strength);
  ring.style.stroke = col;
  $("total-score").style.color = col;
  ring.style.strokeDashoffset =
    circumference - (strength / 100) * circumference;

  $("hero-keyword-score").textContent = `${kwScore}%`;
  $("hero-target-score").textContent = `${targetScore}`;

  const bandEl = $("score-band");
  bandEl.textContent = `${data.band} Shortlist Odds`;
  bandEl.className = `band-pill ${bandClass(data.band)}`;
  $("score-band-desc").textContent = data.band_description || "";

  $("sub-kw").textContent = `${data.subscores.keyword_match}`;
  $("bar-kw").style.width = `${data.subscores.keyword_match}%`;
  $("sub-fmt").textContent = `${data.subscores.format_structure}`;
  $("bar-fmt").style.width = `${data.subscores.format_structure}%`;
  $("sub-fit").textContent = `${data.subscores.role_fit}`;
  $("bar-fit").style.width = `${data.subscores.role_fit}%`;

  // Models used badge
  if (data.models_used) {
    $("models-used-badge").textContent =
      `MODELS: ${data.models_used.text} + ${data.models_used.rubric}`;
  }

  // Target Roadmap KPIs
  $("kpi-current").textContent = `${strength} / 100`;
  $("kpi-keyword").textContent = `${kwScore}%`;
  $("kpi-kw-pts").textContent =
    `${data.keywords.earned_pts ?? 0} / ${data.keywords.max_pts ?? 45} pts`;
  $("kpi-achievable").textContent =
    `${roadmap.achievable_now ?? strength} / 100`;
  $("kpi-target").textContent = `${targetScore} / 100`;
  const gapPts = Number(roadmap.gap_to_target) || 0;
  $("kpi-gap").textContent =
    gapPts > 0 ? `+${gapPts} pts needed` : "Target cleared";

  $("target-summary-text").textContent = roadmap.summary || "";
  const actionPlan = roadmap.action_plan || [];
  $("target-action-plan").innerHTML = actionPlan.length
    ? actionPlan
        .map(
          (a) => `
        <div class="action-card">
          <div class="action-card-top">
            <span class="action-card-title">${escapeHtml(a.category)}</span>
            <span class="pts-badge">+${escapeHtml(a.potential_pts)} pts</span>
          </div>
          <p>${escapeHtml(a.detail)}</p>
        </div>
      `,
        )
        .join("")
    : `<div class="action-card"><p>Your resume already meets or exceeds all core ATS targets.</p></div>`;

  // Section-Wise % Improvement Needed
  $("format-meta").textContent =
    `${data.format.word_count} WORDS · ${data.format.quantified_lines} QUANTIFIED LINES`;
  const sections = data.section_improvements || [];
  $("section-improvements-list").innerHTML = sections
    .map((s) => {
      const need = Number(s.improvement_needed_pct) || 0;
      const needClass =
        need === 0 ? "need-ok" : need >= 25 ? "need-high" : "need-med";
      const needLabel = need === 0 ? "On Target" : `Need +${need}%`;
      const barCol = scoreColor(s.current_pct);
      return `
      <div class="sec-card">
        <div class="sec-card-head">
          <span class="sec-name">${escapeHtml(s.section)}</span>
          <div class="sec-badges">
            <span class="prio-tag">${escapeHtml(s.priority)}</span>
            <span class="need-pill ${needClass}">${escapeHtml(needLabel)}</span>
          </div>
        </div>
        <div class="sec-bar-wrap" title="Yellow marker shows ${escapeHtml(s.target_pct)}% target">
          <div class="sec-bar-fill" style="width:${s.current_pct}%; background:${barCol};"></div>
          <div class="sec-target-marker" style="left:${s.target_pct}%;"></div>
        </div>
        <div class="sec-meta">
          <span>Current: ${escapeHtml(s.current_pct)}%</span>
          <span>Target: ${escapeHtml(s.target_pct)}% · ${escapeHtml(s.status)}</span>
        </div>
      </div>
    `;
    })
    .join("");

  // Keyword Strength & What-If Simulator
  const missing = data.keywords.missing || [];
  const matched = data.keywords.matched || [];
  $("count-missing-all").textContent = missing.length;
  $("count-matched").textContent = matched.length;

  const missingContainer = $("kw-missing-table");
  missingContainer.innerHTML = missing.length
    ? missing
        .map((m, idx) => {
          const key = `add:${idx}`;
          const reqLabel = m.required ? "Required" : "Nice-to-Have";
          const lift = Number(m.point_lift ?? m.max_pts ?? 0).toFixed(1);
          return `
          <label class="kw-row selectable" data-sim-key="${key}">
            <div class="kw-left">
              <input type="checkbox" class="kw-check" data-sim-key="${key}" data-action="add" data-keyword="${escapeHtml(m.keyword)}" data-lift="${lift}" />
              <div>
                <span class="kw-name">${escapeHtml(m.keyword)}</span>
                <span class="kw-sub">${reqLabel} · Mentioned ${escapeHtml(m.jd_mentions || 1)}× in JD</span>
              </div>
            </div>
            <div class="kw-right">
              <span class="pts-badge">+${lift} pts</span>
              <span class="tier-tag ${tierClass(m.strength_tier)}">${escapeHtml(m.strength_tier || "Medium")} Strength</span>
            </div>
          </label>
        `;
        })
        .join("")
    : `<div class="kw-row"><span class="kw-sub" style="color:#bbf7d0;">All JD keywords are already present in your resume!</span></div>`;

  const matchedContainer = $("kw-matched-table");
  matchedContainer.innerHTML = matched.length
    ? matched
        .map((m, idx) => {
          const lift = Number(m.upgrade_lift || 0);
          const canUpgrade = lift >= 0.4;
          const key = `upg:${idx}`;
          return `
          <${canUpgrade ? "label" : "div"} class="kw-row ${canUpgrade ? "selectable" : ""}" data-sim-key="${key}">
            <div class="kw-left">
              ${
                canUpgrade
                  ? `<input type="checkbox" class="kw-check" data-sim-key="${key}" data-action="upgrade" data-keyword="${escapeHtml(m.keyword)}" data-lift="${lift.toFixed(1)}" />`
                  : `<span class="dot dot-green" style="margin-top:0.5rem;"></span>`
              }
              <div>
                <span class="kw-name">${escapeHtml(m.keyword)}</span>
                <span class="kw-sub">
                  ${escapeHtml(m.where || "Resume")} · ${escapeHtml(m.earned_pts)}/${escapeHtml(m.max_pts)} pts
                  ${canUpgrade ? ` · Prove in Experience for +${lift.toFixed(1)} pts` : ""}
                </span>
              </div>
            </div>
            <div class="kw-right">
              <span class="tier-tag ${evidenceClass(m.evidence)}">${escapeHtml(m.evidence || "Strong")}</span>
              <span class="tile-meta">${escapeHtml(m.strength_tier || "Medium")} wt</span>
            </div>
          </${canUpgrade ? "label" : "div"}>
        `;
        })
        .join("")
    : `<div class="kw-row"><span class="kw-sub">No JD keywords matched yet.</span></div>`;

  // Bind What-If checkboxes
  document.querySelectorAll(".kw-check").forEach((cb) => {
    cb.addEventListener("change", () => {
      const key = cb.dataset.simKey;
      const row = cb.closest(".kw-row");
      if (cb.checked) {
        state.simSelections.set(key, {
          keyword: cb.dataset.keyword,
          action: cb.dataset.action,
          lift: parseFloat(cb.dataset.lift) || 0,
        });
        row?.classList.add("checked");
      } else {
        state.simSelections.delete(key);
        row?.classList.remove("checked");
      }
      updateSimulatorTotals();
    });
  });
  updateSimulatorTotals();

  // Recruiter reasoning, format, strengths, gaps, suggestions
  $("fit-reasoning").textContent = data.role_fit.reasoning || "";

  const issues = data.format.issues || [];
  $("format-issues").innerHTML = issues.length
    ? issues
        .map(
          (i) =>
            `<li><strong>${escapeHtml(i.check)} (-${escapeHtml(i.points_lost)} pts):</strong> ${escapeHtml(i.fix)}</li>`,
        )
        .join("")
    : `<li style="color:#bbf7d0;">All ATS format &amp; structure checks passed.</li>`;

  const strengths = data.role_fit.strengths || [];
  $("fit-strengths").innerHTML = strengths.length
    ? strengths.map((s) => `<li>${escapeHtml(s)}</li>`).join("")
    : `<li>No specific strengths highlighted.</li>`;

  const gaps = data.role_fit.gaps || [];
  $("fit-gaps").innerHTML = gaps.length
    ? gaps.map((g) => `<li>${escapeHtml(g)}</li>`).join("")
    : `<li style="color:#bbf7d0;">No major experience gaps identified.</li>`;

  const suggestions = data.role_fit.suggestions || [];
  $("fit-suggestions").innerHTML = suggestions.length
    ? suggestions
        .map(
          (s) =>
            `<li><span class="sec-tag">${escapeHtml(s.section)}</span><strong>${escapeHtml(s.issue)}</strong> — ${escapeHtml(s.fix)}</li>`,
        )
        .join("")
    : `<li>No section-level edits needed.</li>`;

  $("results-section").scrollIntoView({ behavior: "smooth", block: "start" });
}

/* ---------------- 1. Analyze ---------------- */
$("analyze-btn").addEventListener("click", async () => {
  clearError();
  const jdText = $("jd-input").value.trim();
  const resumeText = $("resume-input").value.trim();
  const file = state.selectedFile || fileInput.files[0];

  if (jdText.length < 100) {
    return showError("Paste a full job description (at least 100 characters).");
  }
  if (!file && resumeText.length < 150) {
    return showError(
      "Upload a resume file or paste at least 150 characters of resume text.",
    );
  }

  const fd = new FormData();
  fd.append("jd_text", jdText);
  fd.append("resume_text", resumeText);
  if (file) fd.append("resume_file", file);

  const btn = $("analyze-btn");
  const defaultHtml = `<span>Check my resume</span><kbd>↵</kbd>`;
  setLoading(btn, true, "Analyzing...", defaultHtml);
  $("telemetry-status").textContent = "RUNNING...";
  try {
    const resp = await fetch("/api/analyze", { method: "POST", body: fd });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || "Analysis failed.");

    state.analysis = data;
    state.extractedResumeText = data.extracted_resume_text || resumeText;
    if (file && state.extractedResumeText && !resumeText) {
      $("resume-input").value = state.extractedResumeText;
      $("resume-count").textContent =
        `${state.extractedResumeText.length.toLocaleString()} / 30,000`;
    }
    renderAnalysis(data);
  } catch (err) {
    $("telemetry-status").textContent = "ERROR";
    showError(err.message || "Network error while analyzing resume.");
  } finally {
    setLoading(btn, false, "", defaultHtml);
  }
});

/* ---------------- 2. Tailor ---------------- */
$("tailor-btn").addEventListener("click", async () => {
  clearError();
  if (!state.analysis) return showError("Run 'Check my resume' first.");

  const btn = $("tailor-btn");
  const defaultHtml = `<span>Build resume for this role</span>`;
  setLoading(btn, true, "Building...", defaultHtml);
  try {
    const resp = await fetch("/api/tailor", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        jd_text: $("jd-input").value.trim(),
        resume_text:
          state.extractedResumeText || $("resume-input").value.trim(),
        extra_facts: $("extra-facts").value.trim(),
        analysis: state.analysis,
      }),
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || "Tailoring failed.");

    state.tailoredJson = data.resume_json;
    state.tailoredPlainText = data.plain_text;

    const oldScore = data.original_score.final_score;
    const newScore = data.new_score.final_score;
    const diff = newScore - oldScore;

    $("tailor-model-meta").textContent = data.model_used
      ? `WRITTEN BY ${data.model_used}`
      : "";
    $("orig-score-cmp").textContent = `${oldScore}/100`;
    $("orig-sub-cmp").textContent =
      `KW ${data.original_score.subscores.keyword_match}% · FMT ${data.original_score.subscores.format_structure} · FIT ${data.original_score.subscores.role_fit}`;

    $("new-score-cmp").textContent = `${newScore}/100`;
    $("new-sub-cmp").textContent =
      `KW ${data.new_score.subscores.keyword_match}% · FMT ${data.new_score.subscores.format_structure} · FIT ${data.new_score.subscores.role_fit}`;

    const deltaEl = $("score-delta");
    deltaEl.classList.remove("hidden", "flat");
    if (diff > 0) {
      deltaEl.textContent = `+${diff} PTS`;
    } else {
      deltaEl.classList.add("flat");
      deltaEl.textContent = diff === 0 ? "0 PTS" : `${diff} PTS`;
    }

    $("tailored-preview").textContent = data.plain_text;

    $("changes-list").innerHTML = (data.changes || []).length
      ? data.changes.map((c) => `<li>${escapeHtml(c)}</li>`).join("")
      : `<li>Formatted into single-column ATS structure.</li>`;

    const confirmItems = data.needs_confirmation || [];
    const confirmList = $("confirm-list");
    confirmList.innerHTML = confirmItems.length
      ? confirmItems
          .map(
            (n, i) =>
              `<li class="confirm-item" data-idx="${i}" title="Click to add to Extra Facts"><span>${escapeHtml(n)}</span><span class="confirm-plus">+ ADD</span></li>`,
          )
          .join("")
      : `<li style="color:#bbf7d0;">No unconfirmed JD requirements remaining.</li>`;

    confirmList.querySelectorAll(".confirm-item").forEach((li) => {
      li.addEventListener("click", () => {
        const text = confirmItems[Number(li.dataset.idx)];
        const ta = $("extra-facts");
        const prefix = ta.value.trim() ? "\n" : "";
        ta.value = `${ta.value}${prefix}- Confirmed experience with ${text}: `;
        ta.dispatchEvent(new Event("input"));
        ta.focus();
        ta.scrollIntoView({ behavior: "smooth", block: "center" });
      });
    });

    $("tailored-section").classList.remove("hidden");
    $("tailored-section").scrollIntoView({
      behavior: "smooth",
      block: "start",
    });
  } catch (err) {
    showError(err.message || "Could not generate tailored resume.");
  } finally {
    setLoading(btn, false, "", defaultHtml);
  }
});

/* ---------------- 3. Exports ---------------- */
async function downloadExport(fmt, btnId, label) {
  clearError();
  if (!state.tailoredJson)
    return showError("Generate a tailored resume first.");
  const btn = $(btnId);
  setLoading(btn, true, `Exporting .${fmt}...`, label);
  try {
    const resp = await fetch(`/api/export/${fmt}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ resume_json: state.tailoredJson }),
    });
    if (!resp.ok) {
      const errData = await resp.json().catch(() => ({}));
      throw new Error(errData.error || `Failed to export .${fmt}`);
    }
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `ResumeFit_Tailored.${fmt}`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  } catch (err) {
    showError(err.message);
  } finally {
    setLoading(btn, false, "", label);
  }
}

$("download-docx-btn").addEventListener("click", () =>
  downloadExport("docx", "download-docx-btn", "Download .docx"),
);
$("download-pdf-btn").addEventListener("click", () =>
  downloadExport("pdf", "download-pdf-btn", "Download .pdf"),
);

$("copy-text-btn").addEventListener("click", async () => {
  if (!state.tailoredPlainText) return;
  try {
    await navigator.clipboard.writeText(state.tailoredPlainText);
    const btn = $("copy-text-btn");
    btn.textContent = "Copied!";
    setTimeout(() => {
      btn.textContent = "Copy plain text";
    }, 1800);
  } catch {
    showError(
      "Clipboard copy failed. Select and copy manually from the preview box.",
    );
  }
});

/* ---------------- 4. Multi-JD Ranker ---------------- */
$("compare-btn").addEventListener("click", async () => {
  clearError();
  const resumeText =
    state.extractedResumeText || $("resume-input").value.trim();
  const file = state.selectedFile || fileInput.files[0];
  if (!file && resumeText.length < 150) {
    return showError("Enter or upload your resume in the Analyzer tab first.");
  }

  const fd = new FormData();
  fd.append("resume_text", resumeText);
  if (file) fd.append("resume_file", file);
  for (const i of [1, 2, 3]) {
    fd.append(
      `jd_label_${i}`,
      $(`cmp-label-${i}`).value.trim() || `Role #${i}`,
    );
    fd.append(`jd_text_${i}`, $(`cmp-jd-${i}`).value.trim());
  }

  const btn = $("compare-btn");
  const defaultHtml = `<span>Rank Job Descriptions</span><kbd>↵</kbd>`;
  setLoading(btn, true, "Ranking...", defaultHtml);
  try {
    const resp = await fetch("/api/compare", { method: "POST", body: fd });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || "Comparison failed.");

    const container = $("compare-results");
    container.innerHTML = data.rankings
      .map(
        (r, idx) => `
      <div class="bento-card mb">
        <div class="tile-header">
          <div style="display:flex; align-items:center; gap:0.75rem; flex-wrap:wrap;">
            <span class="rank-num ${idx === 0 ? "first" : ""}">#${idx + 1}</span>
            <strong style="font-size:1.1rem;">${escapeHtml(r.label)}</strong>
          </div>
          <span class="band-pill ${bandClass(r.band)}">${escapeHtml(r.final_score)}/100 · ${escapeHtml(r.band)}</span>
        </div>
        <div class="tile-meta" style="margin-bottom:0.75rem;">
          KEYWORD SCORE ${escapeHtml(r.keyword_score ?? r.subscores.keyword_match)}% · FORMAT ${escapeHtml(r.subscores.format_structure)} · ROLE FIT ${escapeHtml(r.subscores.role_fit)} · TARGET ${escapeHtml(r.target_score ?? 85)}
        </div>
        <p class="verdict-text" style="margin-bottom:0.95rem;">${escapeHtml(r.reasoning)}</p>
        <div class="chips">
          ${
            r.missing_required.length
              ? r.missing_required
                  .map(
                    (k) =>
                      `<span class="chip chip-red">${escapeHtml(k)}</span>`,
                  )
                  .join("")
              : `<span class="chip chip-green">All required keywords matched</span>`
          }
        </div>
      </div>
    `,
      )
      .join("");
    container.classList.remove("hidden");
    container.scrollIntoView({ behavior: "smooth", block: "start" });
  } catch (err) {
    showError(err.message);
  } finally {
    setLoading(btn, false, "", defaultHtml);
  }
});

/* ---------------- 5. Cover Letter ---------------- */
$("cover-btn").addEventListener("click", async () => {
  clearError();
  const jdText = $("jd-input").value.trim();
  const resumeText =
    state.extractedResumeText || $("resume-input").value.trim();
  if (jdText.length < 100 || resumeText.length < 150) {
    return showError(
      "Enter both a Job Description and Resume in the Analyzer tab first.",
    );
  }

  const btn = $("cover-btn");
  const defaultHtml = `<span>Generate Cover Letter</span><kbd>↵</kbd>`;
  setLoading(btn, true, "Writing...", defaultHtml);
  try {
    const resp = await fetch("/api/cover-letter", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        jd_text: jdText,
        resume_text: resumeText,
        extra_facts: $("extra-facts").value.trim(),
      }),
    });
    const data = await resp.json();
    if (!resp.ok)
      throw new Error(data.error || "Cover letter generation failed.");

    const lines = [];
    if (data.subject) lines.push(`Subject: ${data.subject}`, "");
    if (data.salutation) lines.push(data.salutation, "");
    (data.paragraphs || []).forEach((p) => lines.push(p, ""));
    if (data.sign_off) lines.push(data.sign_off);

    state.coverLetterText = lines.join("\n").trim();
    $("cover-output").textContent = state.coverLetterText;
    $("cover-output").classList.remove("hidden");
    $("copy-cover-btn").classList.remove("hidden");
  } catch (err) {
    showError(err.message);
  } finally {
    setLoading(btn, false, "", defaultHtml);
  }
});

$("copy-cover-btn").addEventListener("click", async () => {
  if (!state.coverLetterText) return;
  try {
    await navigator.clipboard.writeText(state.coverLetterText);
    const btn = $("copy-cover-btn");
    btn.textContent = "Copied!";
    setTimeout(() => {
      btn.textContent = "Copy Cover Letter";
    }, 1800);
  } catch {
    showError("Clipboard copy failed.");
  }
});
