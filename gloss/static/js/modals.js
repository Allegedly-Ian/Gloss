/**
 * Modals for Settings (BYOK LLM slots, masked API keys, PDF Library OAuth/MCP, Scheduler),
 * New Paper creation, Markdown/JSON Outline Import, Raw-Outline Parse+Preview+Apply,
 * and Selectable Physics-to-Metaphysics Templates.
 */

import { api } from "./api.js";
import { escapeHtml, flushPendingAutosaves, showToast, state } from "./state.js";

let modalCallbacks = {
  onPaperCreated: async () => {},
  onPaperUpdated: async () => {},
  onSettingsUpdated: async () => {},
};

export function configureModalCallbacks(cbs) {
  modalCallbacks = { ...modalCallbacks, ...cbs };
}

export function closeModal() {
  const backdrop = document.getElementById("modal-backdrop");
  const card = document.getElementById("modal-card");
  if (backdrop) backdrop.classList.add("hidden");
  if (card) card.innerHTML = "";
}

function showModalHtml(innerHtml) {
  const backdrop = document.getElementById("modal-backdrop");
  const card = document.getElementById("modal-card");
  if (!backdrop || !card) return;
  card.innerHTML = innerHtml;
  backdrop.classList.remove("hidden");
}

function renderProviderOptions(selected) {
  const items = [
    ["gemini", "Google Gemini"],
    ["anthropic", "Anthropic Claude"],
    ["openai", "OpenAI / Compatible"],
  ];
  return items
    .map(
      ([val, label]) =>
        `<option value="${val}" ${selected === val ? "selected" : ""}>${label}</option>`
    )
    .join("");
}

export async function openSettingsModal() {
  const settings = await api.getSettings();
  state.settings = settings;
  const providers = settings.providers || {};

  const renderKeyField = (prov, label) => {
    const info = providers[prov] || { has_key: false, masked_key: "" };
    const statusLabel = info.has_key
      ? `Stored (${escapeHtml(info.masked_key)})`
      : "Not configured";
    return `
      <div class="form-field">
        <label>${label} API Key &mdash; <span style="font-weight: 500; color: var(--ink-muted);">${statusLabel}</span></label>
        <div style="display: flex; gap: 8px; align-items: center;">
          <input
            type="password"
            id="set-key-${prov}"
            class="form-input"
            style="flex: 1;"
            autocomplete="off"
            placeholder="${info.has_key ? "Leave blank to keep stored key" : "Paste API key..."}"
          />
          ${
            info.has_key
              ? `<label class="checkbox-inline"><input type="checkbox" id="clear-key-${prov}" /> Clear</label>`
              : ""
          }
        </div>
      </div>
    `;
  };

  showModalHtml(`
    <div class="modal-header">
      <h2 class="modal-title">Gloss Settings</h2>
      <button class="icon-btn" type="button" data-modal-close>&times;</button>
    </div>

    <form id="settings-form">
      <div class="form-section">
        <h3 class="form-section-title">1. Frontier Accuracy Model (Hourly &amp; Manual Red/Yellow/Green Grading)</h3>
        <div class="form-grid">
          <div class="form-field">
            <label for="set-frontier-provider">Provider</label>
            <select id="set-frontier-provider" class="form-select">
              ${renderProviderOptions(settings.frontier.provider)}
            </select>
          </div>
          <div class="form-field">
            <label for="set-frontier-model">Model</label>
            <input type="text" id="set-frontier-model" class="form-input" value="${escapeHtml(
              settings.frontier.model
            )}" required />
          </div>
        </div>
        <div class="form-field" style="margin-bottom: 0;">
          <label for="set-frontier-baseurl">Custom Base URL Override (optional)</label>
          <input type="text" id="set-frontier-baseurl" class="form-input" value="${escapeHtml(
            settings.frontier.base_url || ""
          )}" placeholder="Default provider endpoint" />
        </div>
      </div>

      <div class="form-section">
        <h3 class="form-section-title">2. Fast Real-Time Coach Model (Sentence/Clause Job Guidance)</h3>
        <div class="form-grid">
          <div class="form-field">
            <label for="set-fast-provider">Provider</label>
            <select id="set-fast-provider" class="form-select">
              ${renderProviderOptions(settings.fast.provider)}
            </select>
          </div>
          <div class="form-field">
            <label for="set-fast-model">Model</label>
            <input type="text" id="set-fast-model" class="form-input" value="${escapeHtml(
              settings.fast.model
            )}" required />
          </div>
        </div>
        <div class="form-field">
          <label for="set-fast-baseurl">Custom Base URL Override (optional)</label>
          <input type="text" id="set-fast-baseurl" class="form-input" value="${escapeHtml(
            settings.fast.base_url || ""
          )}" placeholder="Default provider endpoint" />
        </div>
        <div class="form-field" style="margin-bottom: 0;">
          <label for="set-example-slot">Outline Example Generation Slot</label>
          <select id="set-example-slot" class="form-select">
            <option value="fast" ${settings.example_slot !== "frontier" ? "selected" : ""}>Fast Real-Time Coach Model</option>
            <option value="frontier" ${settings.example_slot === "frontier" ? "selected" : ""}>Frontier Accuracy Model</option>
          </select>
        </div>
      </div>

      <div class="form-section">
        <h3 class="form-section-title">3. Provider API Keys (Stored Locally with 0600 Permissions)</h3>
        ${renderKeyField("gemini", "Google Gemini")}
        ${renderKeyField("anthropic", "Anthropic")}
        ${renderKeyField("openai", "OpenAI / Compatible")}
      </div>

      <div class="form-section">
        <h3 class="form-section-title">4. PDF Library MCP Server (OAuth 2.1 + PKCE)</h3>
        <div class="form-field">
          <label for="set-lib-url">Library Server Base URL</label>
          <input type="text" id="set-lib-url" class="form-input" value="${escapeHtml(
            settings.library_url || ""
          )}" placeholder="https://library.example.com" />
        </div>
        <div class="form-field">
          <label for="set-lib-pw">Library Password &mdash; <span style="font-weight: 500; color: var(--ink-muted);">${
            settings.library_has_password
              ? `Stored (${escapeHtml(settings.library_masked_password)})`
              : "Not configured"
          }</span></label>
          <div style="display: flex; gap: 8px; align-items: center;">
            <input type="password" id="set-lib-pw" class="form-input" style="flex: 1;" autocomplete="off" placeholder="${
              settings.library_has_password
                ? "Leave blank to keep stored password"
                : "Library login password"
            }" />
            ${
              settings.library_has_password
                ? `<label class="checkbox-inline"><input type="checkbox" id="clear-lib-pw" /> Clear</label>`
                : ""
            }
          </div>
        </div>
        <div class="form-field">
          <label for="set-lib-bearer">Direct Bearer Access Token Override (optional) &mdash; <span style="font-weight: 500; color: var(--ink-muted);">${
            settings.library_has_bearer_token
              ? `Stored (${escapeHtml(settings.library_masked_bearer_token)})`
              : "None"
          }</span></label>
          <div style="display: flex; gap: 8px; align-items: center;">
            <input type="password" id="set-lib-bearer" class="form-input" style="flex: 1;" autocomplete="off" placeholder="${
              settings.library_has_bearer_token
                ? "Leave blank to keep override"
                : "Optional direct Bearer token"
            }" />
            ${
              settings.library_has_bearer_token
                ? `<label class="checkbox-inline"><input type="checkbox" id="clear-lib-bearer" /> Clear</label>`
                : ""
            }
          </div>
        </div>
        <button id="test-lib-conn-btn" class="btn btn-light" type="button">
          Save &amp; Test PDF Library Connection
        </button>
      </div>

      <div class="form-section" style="margin-bottom: 0;">
        <h3 class="form-section-title">5. Hourly Background Accuracy Scheduler</h3>
        <div class="form-grid">
          <div class="form-field" style="justify-content: center;">
            <label class="checkbox-inline">
              <input type="checkbox" id="set-sched-enabled" ${
                settings.scheduler_enabled ? "checked" : ""
              } />
              <span>Enable periodic accuracy sweeps</span>
            </label>
          </div>
          <div class="form-field" style="margin-bottom: 0;">
            <label for="set-sched-interval">Sweep Interval (seconds, default 3600)</label>
            <input type="number" id="set-sched-interval" class="form-input" min="1" value="${
              settings.scheduler_interval_seconds || 3600
            }" required />
          </div>
        </div>
      </div>

      <div class="modal-footer">
        <button class="btn btn-light" type="button" data-modal-close>Cancel</button>
        <button class="btn btn-primary" type="submit">Save Settings</button>
      </div>
    </form>
  `);

  const collectPatch = () => {
    const api_keys = {};
    for (const prov of ["gemini", "anthropic", "openai"]) {
      const clearEl = document.getElementById(`clear-key-${prov}`);
      const valEl = document.getElementById(`set-key-${prov}`);
      if (clearEl && clearEl.checked) {
        api_keys[prov] = "";
      } else if (valEl && valEl.value.trim()) {
        api_keys[prov] = valEl.value.trim();
      }
    }

    const patch = {
      frontier: {
        provider: document.getElementById("set-frontier-provider").value,
        model: document.getElementById("set-frontier-model").value.trim(),
        base_url: document.getElementById("set-frontier-baseurl").value.trim(),
      },
      fast: {
        provider: document.getElementById("set-fast-provider").value,
        model: document.getElementById("set-fast-model").value.trim(),
        base_url: document.getElementById("set-fast-baseurl").value.trim(),
      },
      example_slot: document.getElementById("set-example-slot").value,
      api_keys,
      library_url: document.getElementById("set-lib-url").value.trim(),
      scheduler_enabled: document.getElementById("set-sched-enabled").checked,
      scheduler_interval_seconds: Number(document.getElementById("set-sched-interval").value || 3600),
    };

    const clearPw = document.getElementById("clear-lib-pw");
    const pwInput = document.getElementById("set-lib-pw");
    if (clearPw && clearPw.checked) {
      patch.library_password = "";
    } else if (pwInput && pwInput.value) {
      patch.library_password = pwInput.value;
    }

    const clearBearer = document.getElementById("clear-lib-bearer");
    const bearerInput = document.getElementById("set-lib-bearer");
    if (clearBearer && clearBearer.checked) {
      patch.library_bearer_token = "";
    } else if (bearerInput && bearerInput.value.trim()) {
      patch.library_bearer_token = bearerInput.value.trim();
    }

    return patch;
  };

  // Auto-switch preset model suggestion when provider dropdown changes if model belongs to previous preset
  for (const slot of ["frontier", "fast"]) {
    const provSel = document.getElementById(`set-${slot}-provider`);
    const modelInput = document.getElementById(`set-${slot}-model`);
    if (provSel && modelInput) {
      provSel.addEventListener("change", () => {
        const pInfo = providers[provSel.value]?.presets;
        if (pInfo) {
          const list = slot === "frontier" ? pInfo.frontier_models : pInfo.fast_models;
          if (Array.isArray(list) && list.length > 0) {
            modelInput.value = list[0];
          }
        }
      });
    }
  }

  document.getElementById("test-lib-conn-btn")?.addEventListener("click", async (ev) => {
    const btn = ev.currentTarget;
    btn.disabled = true;
    const orig = btn.textContent;
    btn.textContent = "Connecting via OAuth 2.1 + MCP…";
    try {
      const updated = await api.updateSettings(collectPatch());
      state.settings = updated;
      const conn = await api.connectLibrary(true);
      await modalCallbacks.onSettingsUpdated();
      showToast(`Connected to PDF Library (${conn.library_url}).`, "success");
    } catch (err) {
      await modalCallbacks.onSettingsUpdated();
      showToast(`Library connection failed: ${err.message}`, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = orig;
    }
  });

  document.getElementById("settings-form")?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    try {
      const updated = await api.updateSettings(collectPatch());
      state.settings = updated;
      await modalCallbacks.onSettingsUpdated();
      closeModal();
      showToast("Settings saved.", "success");
    } catch (err) {
      showToast(err.message, "error");
    }
  });
}

export function openNewPaperModal() {
  showModalHtml(`
    <div class="modal-header">
      <h2 class="modal-title">New Philosophy Paper</h2>
      <button class="icon-btn" type="button" data-modal-close>&times;</button>
    </div>
    <form id="new-paper-form">
      <div class="form-field">
        <label for="new-paper-title">Paper Title</label>
        <input type="text" id="new-paper-title" class="form-input" placeholder="e.g. Temporal Passage and Special Relativity" required />
      </div>
      <div class="form-field">
        <label for="new-paper-author">Author (optional)</label>
        <input type="text" id="new-paper-author" class="form-input" placeholder="Author name" />
      </div>
      <div class="form-field">
        <label for="new-paper-thesis">Central Thesis (optional)</label>
        <textarea id="new-paper-thesis" class="form-textarea" style="font-family: var(--font-serif); min-height: 80px;" placeholder="State the core thesis your sections and paragraphs will establish..."></textarea>
      </div>
      <div class="modal-footer">
        <button class="btn btn-light" type="button" data-modal-close>Cancel</button>
        <button class="btn btn-primary" type="submit">Create Paper</button>
      </div>
    </form>
  `);

  document.getElementById("new-paper-form")?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    try {
      const created = await api.createPaper({
        title: document.getElementById("new-paper-title").value.trim(),
        author: document.getElementById("new-paper-author").value.trim(),
        thesis: document.getElementById("new-paper-thesis").value.trim(),
        init_structure: true,
      });
      closeModal();
      await modalCallbacks.onPaperCreated(created.id);
      showToast("Created new paper.", "success");
    } catch (err) {
      showToast(err.message, "error");
    }
  });
}

export function openImportOutlineModal() {
  const sampleMdHint = `# Newton's Bucket and Relational Motion
Thesis: Relationalism cannot explain inertial effects without covertly positing affine spacetime structure.

## 1. The Rotating Bucket Experiment
Job: Reconstruct Newton's water-bucket argument against Descartes's local-motion relationism.

### Paragraph 1: Contrast relative rest and concave water surface across stages of spin
- State the initial stage where the bucket spins relative to the flat water surface.
- Describe steady co-rotation where water and bucket have zero relative motion yet water climbs the walls.`;

  showModalHtml(`
    <div class="modal-header">
      <h2 class="modal-title">Import Structured Outline (Markdown or JSON)</h2>
      <button class="icon-btn" type="button" data-modal-close>&times;</button>
    </div>
    <form id="import-outline-form">
      <div class="form-grid">
        <div class="form-field">
          <label for="import-format">Format</label>
          <select id="import-format" class="form-select">
            <option value="auto">Auto-detect (Markdown or JSON)</option>
            <option value="markdown">Markdown (# Paper / ## Section / ### Paragraph / - Part)</option>
            <option value="json">JSON Outline</option>
          </select>
        </div>
        <div class="form-field">
          <label for="import-file-input">Load from File (.md / .json)</label>
          <input type="file" id="import-file-input" class="form-input" accept=".md,.markdown,.txt,.json" />
        </div>
      </div>
      <div class="form-field">
        <label for="import-outline-content">Outline Content</label>
        <textarea id="import-outline-content" class="form-textarea" style="min-height: 230px;" placeholder="${escapeHtml(
          sampleMdHint
        )}" required></textarea>
      </div>
      <div class="modal-footer">
        <button class="btn btn-light" type="button" data-modal-close>Cancel</button>
        <button class="btn btn-primary" type="submit">Import Outline</button>
      </div>
    </form>
  `);

  document.getElementById("import-file-input")?.addEventListener("change", (ev) => {
    const file = ev.target.files && ev.target.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      const area = document.getElementById("import-outline-content");
      if (area && typeof reader.result === "string") {
        area.value = reader.result;
      }
    };
    reader.readAsText(file);
  });

  document.getElementById("import-outline-form")?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    try {
      const imported = await api.importOutline({
        format: document.getElementById("import-format").value,
        content: document.getElementById("import-outline-content").value,
      });
      closeModal();
      await modalCallbacks.onPaperCreated(imported.id);
      showToast(`Imported "${imported.title}".`, "success");
    } catch (err) {
      showToast(err.message, "error");
    }
  });
}

function renderParsedOutlinePreviewHtml(result) {
  const tree = result?.parsed_tree;
  if (!tree || !Array.isArray(tree.sections)) return "";
  const summary = result.summary || {};
  const parserBadge =
    result.parser_used === "ai"
      ? `<span class="preview-badge ai">Parsed via AI</span>`
      : `<span class="preview-badge deterministic">Parsed Deterministically</span>`;
  const warningHtml = result.warning
    ? `<div class="preview-warning">${escapeHtml(result.warning)}</div>`
    : "";

  const sectionsHtml = tree.sections
    .map((sec, sIdx) => {
      const parasHtml = (sec.paragraphs || [])
        .map((para, pIdx) => {
          const partsHtml = (para.parts || [])
            .map(
              (pt, ptIdx) =>
                `<li class="preview-part-item">
                  <span class="preview-code">${sIdx + 1}.${pIdx + 1}.${ptIdx + 1}</span>
                  <span>${escapeHtml(pt.job || "(no job)")}</span>
                </li>`
            )
            .join("");
          return `
            <div class="preview-para">
              <div class="preview-para-head">&para; ${sIdx + 1}.${pIdx + 1}: ${escapeHtml(
            para.job || "(Paragraph)"
          )}</div>
              <ul class="preview-parts-list">${partsHtml}</ul>
            </div>
          `;
        })
        .join("");

      return `
        <div class="preview-section">
          <div class="preview-sec-head">${escapeHtml(sec.title || `Section ${sIdx + 1}`)}</div>
          ${
            sec.job
              ? `<div class="preview-sec-job"><strong>Job:</strong> ${escapeHtml(sec.job)}</div>`
              : ""
          }
          ${parasHtml}
        </div>
      `;
    })
    .join("");

  return `
    <div class="preview-summary-bar">
      <span><strong>Preview:</strong> ${summary.section_count || 0} Section(s) &middot; ${
    summary.paragraph_count || 0
  } Paragraph(s) &middot; ${summary.part_count || 0} Part(s)</span>
      ${parserBadge}
    </div>
    ${warningHtml}
    <div class="preview-tree-scroll">${sectionsHtml}</div>
  `;
}

export function openParseOutlineModal() {
  const paper = state.currentPaper;
  if (!paper) {
    showToast("Open or create a paper before parsing raw notes.", "info");
    return;
  }

  const rawHint = `I. General Covariance and the Hole Construction
  A. Define manifold substantivalism and hole diffeomorphisms
    - Identify spacetime with bare manifold M and primitive point identity.
    - Introduce smooth hole diffeomorphism d acting inside open region H.
  B. Derive indeterminism via Leibniz Equivalence
    - Show denying Leibniz Equivalence breaks determinism inside H.

II. Maudlin's Metric Essentialism
  Metric essentialism holds that spacetime points bear their metric relations essentially. Hole-dragged models therefore fail to represent distinct physical possibilities.`;

  showModalHtml(`
    <div class="modal-header">
      <h2 class="modal-title">Parse Raw Outline / Notes into Boxes</h2>
      <button class="icon-btn" type="button" data-modal-close>&times;</button>
    </div>
    <p class="modal-lead">
      Paste messy Roman numerals, indented bullets, or rough prose notes for
      <strong>${escapeHtml(paper.title)}</strong>. Preview the resulting 3-tier boxes safely before applying.
    </p>
    <form id="parse-outline-form">
      <div class="form-grid">
        <div class="form-field">
          <label for="parse-mode">Parser Mode</label>
          <select id="parse-mode" class="form-select">
            <option value="auto">Auto (AI with deterministic fallback)</option>
            <option value="deterministic">Deterministic Only (Instant, offline)</option>
            <option value="ai">AI Only (Strict JSON schema)</option>
          </select>
        </div>
        <div class="form-field">
          <label for="parse-strategy">Apply Strategy</label>
          <select id="parse-strategy" class="form-select">
            <option value="append">Append sections to paper</option>
            <option value="replace">Replace paper sections (keeps paper-scoped readings)</option>
          </select>
        </div>
      </div>

      <div class="form-field">
        <label for="parse-file-input">Load from File (.txt / .md, optional)</label>
        <input type="file" id="parse-file-input" class="form-input" accept=".txt,.md,.markdown" />
      </div>

      <div class="form-field">
        <label for="parse-raw-text">Raw Outline or Notes</label>
        <textarea id="parse-raw-text" class="form-textarea" style="min-height: 170px;" placeholder="${escapeHtml(
          rawHint
        )}" required></textarea>
      </div>

      <div id="parse-preview-box" class="parse-preview-box hidden"></div>

      <div class="modal-footer">
        <button class="btn btn-light" type="button" data-modal-close>Cancel</button>
        <button id="parse-preview-btn" class="btn btn-light" type="button">Preview Boxes</button>
        <button id="parse-apply-btn" class="btn btn-primary" type="submit" disabled>Apply to Paper</button>
      </div>
    </form>
  `);

  let cachedPreview = null;

  const rawArea = document.getElementById("parse-raw-text");
  const modeSel = document.getElementById("parse-mode");
  const stratSel = document.getElementById("parse-strategy");
  const previewBox = document.getElementById("parse-preview-box");
  const previewBtn = document.getElementById("parse-preview-btn");
  const applyBtn = document.getElementById("parse-apply-btn");

  const invalidatePreview = () => {
    cachedPreview = null;
    if (applyBtn) applyBtn.disabled = true;
  };

  rawArea?.addEventListener("input", invalidatePreview);
  modeSel?.addEventListener("change", invalidatePreview);

  document.getElementById("parse-file-input")?.addEventListener("change", (ev) => {
    const file = ev.target.files && ev.target.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      if (rawArea && typeof reader.result === "string") {
        rawArea.value = reader.result;
        invalidatePreview();
      }
    };
    reader.readAsText(file);
  });

  previewBtn?.addEventListener("click", async () => {
    const rawText = rawArea ? rawArea.value : "";
    if (!rawText.trim()) {
      showToast("Paste raw outline notes before previewing.", "info");
      return;
    }
    previewBtn.disabled = true;
    const orig = previewBtn.textContent;
    previewBtn.textContent = "Parsing…";
    try {
      const res = await api.parseOutline(paper.id, {
        raw_text: rawText,
        mode: modeSel ? modeSel.value : "auto",
        strategy: stratSel ? stratSel.value : "append",
        apply: false,
      });
      cachedPreview = res;
      if (previewBox) {
        previewBox.innerHTML = renderParsedOutlinePreviewHtml(res);
        previewBox.classList.remove("hidden");
      }
      if (applyBtn) applyBtn.disabled = false;
    } catch (err) {
      showToast(`Parse preview failed: ${err.message}`, "error");
    } finally {
      previewBtn.disabled = false;
      previewBtn.textContent = orig;
    }
  });

  document.getElementById("parse-outline-form")?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const strategy = stratSel ? stratSel.value : "append";
    if (
      strategy === "replace" &&
      !window.confirm(
        "Replace all existing Sections, Paragraphs, and Parts in this paper? Paper-scoped readings will be preserved, while section/paragraph/part readings will be removed."
      )
    ) {
      return;
    }
    if (applyBtn) applyBtn.disabled = true;
    try {
      await flushPendingAutosaves();
      const payload = cachedPreview?.parsed_tree
        ? {
            parsed_tree: cachedPreview.parsed_tree,
            mode: modeSel ? modeSel.value : "auto",
            strategy,
            apply: true,
          }
        : {
            raw_text: rawArea ? rawArea.value : "",
            mode: modeSel ? modeSel.value : "auto",
            strategy,
            apply: true,
          };
      const res = await api.parseOutline(paper.id, payload);
      closeModal();
      await modalCallbacks.onPaperUpdated(paper.id);
      const s = res.summary || {};
      showToast(
        `Applied ${s.section_count || 0} section(s) / ${s.part_count || 0} part(s) (${strategy}).`,
        "success"
      );
    } catch (err) {
      showToast(`Failed to apply parsed outline: ${err.message}`, "error");
      if (applyBtn) applyBtn.disabled = false;
    }
  });
}

export async function openTemplatePickerModal() {
  let templates = state.templates || [];
  let defaultId = "hole_argument";
  try {
    const res = await api.listTemplates();
    templates = res.templates || [];
    defaultId = res.default_template || defaultId;
    state.templates = templates;
  } catch (err) {
    showToast(`Could not load templates: ${err.message}`, "error");
    return;
  }

  let selectedId = defaultId;

  const renderCards = () =>
    templates
      .map((tpl) => {
        const isSel = tpl.id === selectedId;
        return `
          <label class="template-card ${isSel ? "selected" : ""}" data-template-card="${escapeHtml(
          tpl.id
        )}">
            <div class="template-card-head">
              <input type="radio" name="gloss-template" value="${escapeHtml(tpl.id)}" ${
          isSel ? "checked" : ""
        } />
              <div>
                <div class="template-card-title">${escapeHtml(tpl.name)}</div>
                <div class="template-card-subtitle">${escapeHtml(tpl.subtitle)}</div>
              </div>
            </div>
            <p class="template-card-desc">${escapeHtml(tpl.description)}</p>
            <div class="template-card-meta">
              <span>${tpl.section_count} Sections &middot; ${tpl.paragraph_count} Paragraphs &middot; ${
          tpl.part_count
        } Parts</span>
              ${tpl.is_default ? `<span class="template-default-tag">Default</span>` : ""}
            </div>
          </label>
        `;
      })
      .join("");

  showModalHtml(`
    <div class="modal-header">
      <h2 class="modal-title">Physics-to-Metaphysics Templates</h2>
      <button class="icon-btn" type="button" data-modal-close>&times;</button>
    </div>
    <p class="modal-lead">
      Start from a complete 3-section, 18-part scholarly outline with explicit jobs, illustrative examples, and starter prose.
    </p>
    <form id="template-picker-form">
      <div id="template-picker-grid" class="template-picker-grid">
        ${renderCards()}
      </div>
      <div class="modal-footer">
        <button class="btn btn-light" type="button" data-modal-close>Cancel</button>
        <button id="create-template-btn" class="btn btn-primary" type="submit">Create from Template</button>
      </div>
    </form>
  `);

  const grid = document.getElementById("template-picker-grid");
  grid?.addEventListener("change", (ev) => {
    const input = ev.target;
    if (input && input.name === "gloss-template") {
      selectedId = input.value;
      grid.querySelectorAll("[data-template-card]").forEach((el) => {
        el.classList.toggle("selected", el.dataset.templateCard === selectedId);
      });
    }
  });

  document.getElementById("template-picker-form")?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const btn = document.getElementById("create-template-btn");
    if (btn) btn.disabled = true;
    try {
      await flushPendingAutosaves();
      const created = await api.createSamplePaper(selectedId);
      closeModal();
      await modalCallbacks.onPaperCreated(created.id);
      showToast(`Created template paper: "${created.title}".`, "success");
    } catch (err) {
      showToast(err.message, "error");
      if (btn) btn.disabled = false;
    }
  });
}

export function attachModalEvents() {
  const backdrop = document.getElementById("modal-backdrop");
  if (!backdrop) return;
  backdrop.addEventListener("click", (ev) => {
    if (ev.target === backdrop || ev.target.closest("[data-modal-close]")) {
      closeModal();
    }
  });
  window.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && !backdrop.classList.contains("hidden")) {
      closeModal();
    }
  });
}
