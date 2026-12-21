/**
 * Modals for Settings (BYOK LLM slots, masked API keys, PDF Library OAuth/MCP, Scheduler),
 * New Paper creation, and Markdown/JSON Outline Import.
 */

import { api } from "./api.js";
import { escapeHtml, showToast, state } from "./state.js";

let modalCallbacks = {
  onPaperCreated: async () => {},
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
