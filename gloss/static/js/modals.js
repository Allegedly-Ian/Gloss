/**
 * Modals for Settings (BYOK LLM slots, masked API keys, PDF Library OAuth/MCP, Scheduler),
 * New Paper creation, Markdown/JSON Outline Import, Raw-Outline Parse+Preview+Apply,
 * and Selectable Physics-to-Metaphysics Templates.
 */

import { api } from "./api.js";
import { escapeHtml, flushPendingAutosaves, showToast, state } from "./state.js";
import {
  buildApiKeySetupPatch,
  resolveApiKeyPromptContext,
} from "./workbench_helpers.js";

let modalCallbacks = {
  onPaperCreated: async () => {},
  onPaperUpdated: async () => {},
  onSettingsUpdated: async () => {},
  onJumpToPart: () => {},
  onRunSweep: async () => {},
};

let modalGeneration = 0;
let lastFocusedBeforeModal = null;
let pointerDownOnBackdrop = false;

export function configureModalCallbacks(cbs) {
  modalCallbacks = { ...modalCallbacks, ...cbs };
}

function getModalFocusableElements(card) {
  if (!card) return [];
  return Array.from(
    card.querySelectorAll(
      'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
    )
  ).filter((el) => !el.classList.contains("hidden") && el.offsetParent !== null);
}

export function closeModal() {
  modalGeneration += 1;
  pointerDownOnBackdrop = false;
  const backdrop = document.getElementById("modal-backdrop");
  const card = document.getElementById("modal-card");
  if (backdrop) backdrop.classList.add("hidden");
  if (card) card.innerHTML = "";
  const toRestore = lastFocusedBeforeModal;
  lastFocusedBeforeModal = null;
  if (toRestore && typeof toRestore.focus === "function" && document.contains(toRestore)) {
    try {
      toRestore.focus();
    } catch {
      // Ignore focus errors if element is no longer focusable.
    }
  }
}

function showModalHtml(innerHtml) {
  const backdrop = document.getElementById("modal-backdrop");
  const card = document.getElementById("modal-card");
  if (!backdrop || !card) return;
  if (backdrop.classList.contains("hidden")) {
    lastFocusedBeforeModal = document.activeElement;
  }
  modalGeneration += 1;
  pointerDownOnBackdrop = false;
  card.innerHTML = innerHtml;
  const heading = card.querySelector(".modal-title");
  if (heading && !heading.id) {
    heading.id = "modal-dialog-title";
  }
  backdrop.classList.remove("hidden");
  const focusables = getModalFocusableElements(card);
  const firstInput = focusables.find((el) =>
    ["INPUT", "SELECT", "TEXTAREA"].includes(el.tagName)
  );
  const focusTarget = firstInput || focusables[0] || card;
  if (focusTarget && typeof focusTarget.focus === "function") {
    focusTarget.focus();
  }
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

function getProviderLabel(provider) {
  const labels = {
    gemini: "Google Gemini",
    anthropic: "Anthropic Claude",
    openai: "OpenAI / Compatible",
  };
  return Object.hasOwn(labels, provider) ? labels[provider] : String(provider || "");
}

export async function openApiKeyPromptModal({
  reason = "startup",
  slot = null,
  message = "",
} = {}) {
  const openToken = ++modalGeneration;
  let settings;
  try {
    settings = await api.getSettings();
  } catch (err) {
    showToast(`Could not load settings: ${err.message}`, "error");
    return;
  }
  if (openToken !== modalGeneration) return;
  state.settings = settings;

  const ctx = resolveApiKeyPromptContext(settings, { slot });
  const providers = settings.providers || {};

  const renderSlotStatusPill = (label, configured, slotObj) => {
    const provLabel = getProviderLabel(slotObj?.provider || "gemini");
    const modelName = slotObj?.model || "";
    const stateText = configured ? "Configured" : "Key needed";
    const cls = configured ? "is-configured" : "is-missing";
    return `
      <div class="key-slot-pill ${cls}">
        <span class="key-slot-name">${escapeHtml(label)}</span>
        <span class="key-slot-meta">${escapeHtml(provLabel)} &middot; ${escapeHtml(modelName)}</span>
        <span class="key-slot-state">${escapeHtml(stateText)}</span>
      </div>
    `;
  };

  const describeProviderAssignment = (chosenProv) => {
    const info = providers[chosenProv] || { has_key: false, masked_key: "", ephemeral: false };
    const patchPreview = buildApiKeySetupPatch(settings, {
      provider: chosenProv,
      apiKey: "placeholder",
      persist: ctx.defaultPersist,
      slot,
    });
    const parts = [];
    const frontierTargetProv = patchPreview.frontier?.provider || settings.frontier?.provider;
    const fastTargetProv = patchPreview.fast?.provider || settings.fast?.provider;
    if (frontierTargetProv === chosenProv && !ctx.frontierConfigured) {
      parts.push(
        `Frontier Accuracy (${patchPreview.frontier?.model || settings.frontier?.model || ""})`
      );
    }
    if (fastTargetProv === chosenProv && !ctx.fastConfigured) {
      parts.push(`Fast Coach (${patchPreview.fast?.model || settings.fast?.model || ""})`);
    }
    const existingStatus = info.has_key
      ? info.ephemeral
        ? `Currently loaded for this session (${info.masked_key}).`
        : `Currently saved locally (${info.masked_key}).`
      : "No API key set for this provider yet.";
    const targetNote =
      parts.length > 0
        ? `Will configure ${parts.join(" and ")}.`
        : `Updates the ${getProviderLabel(chosenProv)} API key.`;
    return `${targetNote} ${existingStatus}`;
  };

  let leadMessage =
    "Enter an API key to enable real-time coaching, example generation, and frontier accuracy checks. You can also skip and use the outline editor offline.";
  if (message) {
    leadMessage = message;
  } else if (reason === "missing_api_key") {
    leadMessage =
      slot === "frontier"
        ? "Frontier Accuracy grading requires an API key for the active frontier model slot."
        : slot === "fast"
        ? "Real-time coaching requires an API key for the active fast model slot."
        : "This AI action requires an API key for the active model slot.";
  }

  const localChecked = ctx.defaultPersist ? "checked" : "";
  const sessionChecked = ctx.defaultPersist ? "" : "checked";
  const localDisabled = ctx.ephemeralOnly ? "disabled" : "";

  showModalHtml(`
    <div class="modal-header">
      <h2 class="modal-title">API Key Setup</h2>
      <button class="icon-btn" type="button" data-modal-close aria-label="Close API Key Setup">&times;</button>
    </div>

    <p class="modal-lead">${escapeHtml(leadMessage)}</p>

    <div class="key-prompt-slot-grid" aria-label="Active model slot status">
      ${renderSlotStatusPill("Frontier Accuracy", ctx.frontierConfigured, settings.frontier)}
      ${renderSlotStatusPill("Fast Real-Time Coach", ctx.fastConfigured, settings.fast)}
    </div>

    <form id="api-key-prompt-form">
      <div class="form-section" style="margin-bottom: 12px;">
        <div class="form-field">
          <label for="key-prompt-provider">Provider</label>
          <select id="key-prompt-provider" class="form-select">
            ${renderProviderOptions(ctx.defaultProvider)}
          </select>
          <div id="key-prompt-slot-note" class="key-prompt-slot-note">${escapeHtml(
            describeProviderAssignment(ctx.defaultProvider)
          )}</div>
        </div>

        <div class="form-field" style="margin-bottom: 12px;">
          <label for="key-prompt-input">API Key</label>
          <input
            type="password"
            id="key-prompt-input"
            class="form-input"
            autocomplete="off"
            placeholder="Paste your provider API key..."
            required
          />
        </div>

        <fieldset class="key-persist-fieldset">
          <legend class="key-persist-legend">Storage Mode</legend>
          <label class="key-persist-option ${ctx.ephemeralOnly ? "is-disabled" : ""}" for="key-persist-local">
            <input
              type="radio"
              id="key-persist-local"
              name="key-persist-mode"
              value="local"
              ${localChecked}
              ${localDisabled}
            />
            <span>
              <strong>${window.chrome?.webview ? "Remember locally on this machine" : "Remember locally on this machine (0600)"}</strong>
              <span class="key-persist-desc">Saved unencrypted in <code>secrets.json</code> in your Gloss data folder.</span>
            </span>
          </label>
          <label class="key-persist-option" for="key-persist-session">
            <input
              type="radio"
              id="key-persist-session"
              name="key-persist-mode"
              value="session"
              ${sessionChecked}
            />
            <span>
              <strong>Session only (in memory)</strong>
              <span class="key-persist-desc">Kept in memory until Gloss exits; never written to disk.${
                ctx.ephemeralOnly ? " Active via --ephemeral-keys." : ""
              }</span>
            </span>
          </label>
        </fieldset>
      </div>

      <div class="modal-footer key-prompt-footer">
        <button id="key-prompt-skip-btn" class="btn btn-light" type="button">
          Skip for now (outline only)
        </button>
        <div class="key-prompt-footer-right">
          <button id="key-prompt-full-settings-btn" class="btn btn-ghost" type="button">
            Full Settings&hellip;
          </button>
          <button id="key-prompt-save-btn" class="btn btn-primary" type="submit">
            Save API Key
          </button>
        </div>
      </div>
    </form>
  `);

  const modalGenAtOpen = modalGeneration;
  const provSel = document.getElementById("key-prompt-provider");
  const keyInput = document.getElementById("key-prompt-input");
  const slotNote = document.getElementById("key-prompt-slot-note");
  const form = document.getElementById("api-key-prompt-form");

  // Focus the masked password input directly so users can paste immediately.
  if (keyInput && typeof keyInput.focus === "function") {
    keyInput.focus();
  }

  provSel?.addEventListener("change", () => {
    if (slotNote) {
      slotNote.textContent = describeProviderAssignment(provSel.value);
    }
  });

  document.getElementById("key-prompt-skip-btn")?.addEventListener("click", () => {
    state.apiKeyPromptDismissed = true;
    closeModal();
    showToast(
      "Continuing in outline-only mode. Choose 'Set API Key' in the Gloss menu anytime.",
      "info"
    );
  });

  document.getElementById("key-prompt-full-settings-btn")?.addEventListener("click", () => {
    openSettingsModal();
  });

  form?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const chosenProvider = provSel ? provSel.value : ctx.defaultProvider;
    const rawKey = keyInput ? keyInput.value.trim() : "";
    if (!rawKey) {
      showToast("Paste an API key or choose 'Skip for now (outline only)'.", "info");
      if (keyInput && typeof keyInput.focus === "function") keyInput.focus();
      return;
    }
    const modeInput = form.querySelector('input[name="key-persist-mode"]:checked');
    const persist = !ctx.ephemeralOnly && (!modeInput || modeInput.value === "local");
    const submitBtn = document.getElementById("key-prompt-save-btn");
    if (submitBtn) submitBtn.disabled = true;

    try {
      const patch = buildApiKeySetupPatch(settings, {
        provider: chosenProvider,
        apiKey: rawKey,
        persist,
        slot,
      });
      const updated = await api.updateSettings(patch);
      state.settings = updated;
      await modalCallbacks.onSettingsUpdated();
      if (modalGenAtOpen === modalGeneration) closeModal();
      const label = getProviderLabel(chosenProvider);
      if (persist) {
        showToast(`Saved ${label} API key locally.`, "success");
      } else {
        showToast(`Set ${label} API key for this session only (in memory).`, "success");
      }
    } catch (err) {
      showToast(err.message, "error");
      if (submitBtn && document.contains(submitBtn)) submitBtn.disabled = false;
    }
  });
}

export async function openSettingsModal() {
  const openToken = ++modalGeneration;
  let settings;
  try {
    settings = await api.getSettings();
  } catch (err) {
    showToast(`Could not load settings: ${err.message}`, "error");
    return;
  }
  if (openToken !== modalGeneration) return;
  state.settings = settings;
  const providers = settings.providers || {};

  const renderKeyField = (prov, label) => {
    const info = providers[prov] || { has_key: false, masked_key: "", ephemeral: false };
    const statusLabel = info.has_key
      ? info.ephemeral
        ? `Session only (${escapeHtml(info.masked_key)})`
        : `Stored (${escapeHtml(info.masked_key)})`
      : "Not configured";
    return `
      <div class="form-field">
        <label for="set-key-${prov}">${label} API Key &mdash; <span style="font-weight: 500; color: var(--ink-muted);">${statusLabel}</span></label>
        <div style="display: flex; gap: 8px; align-items: center;">
          <input
            type="password"
            id="set-key-${prov}"
            class="form-input"
            style="flex: 1;"
            autocomplete="off"
            placeholder="${info.has_key ? "Leave blank to keep current key" : "Paste API key..."}"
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
        <h3 class="form-section-title">3. Provider API Keys (Local File or Session Only)</h3>
        ${renderKeyField("gemini", "Google Gemini")}
        ${renderKeyField("anthropic", "Anthropic")}
        ${renderKeyField("openai", "OpenAI / Compatible")}
        <div class="form-field" style="margin-bottom: 0;">
          <label class="checkbox-inline">
            <input
              type="checkbox"
              id="set-keys-persist"
              ${settings.ephemeral_only ? "" : "checked"}
              ${settings.ephemeral_only ? "disabled" : ""}
            />
            <span>${
              settings.ephemeral_only
                ? "Session only (in memory) — locked by --ephemeral-keys"
                : "Remember newly entered API keys in the local secrets.json file"
            }</span>
          </label>
        </div>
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
      persist: settings.ephemeral_only
        ? false
        : Boolean(document.getElementById("set-keys-persist")?.checked ?? true),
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

  const settingsForm = document.getElementById("settings-form");
  const modalGenAtOpen = modalGeneration;

  document.getElementById("test-lib-conn-btn")?.addEventListener("click", async (ev) => {
    if (settingsForm && !settingsForm.reportValidity()) return;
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
      if (modalGenAtOpen === modalGeneration && document.contains(btn)) {
        btn.disabled = false;
        btn.textContent = orig;
      }
    }
  });

  settingsForm?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const submitBtn = settingsForm.querySelector('button[type="submit"]');
    if (submitBtn) submitBtn.disabled = true;
    try {
      const updated = await api.updateSettings(collectPatch());
      state.settings = updated;
      await modalCallbacks.onSettingsUpdated();
      if (modalGenAtOpen === modalGeneration) closeModal();
      showToast("Settings saved.", "success");
    } catch (err) {
      showToast(err.message, "error");
      if (submitBtn && document.contains(submitBtn)) submitBtn.disabled = false;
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

  const form = document.getElementById("new-paper-form");
  form?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const submitBtn = form.querySelector('button[type="submit"]');
    if (submitBtn) submitBtn.disabled = true;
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
      if (submitBtn && document.contains(submitBtn)) submitBtn.disabled = false;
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

  const importForm = document.getElementById("import-outline-form");
  importForm?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const submitBtn = importForm.querySelector('button[type="submit"]');
    if (submitBtn) submitBtn.disabled = true;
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
      if (submitBtn && document.contains(submitBtn)) submitBtn.disabled = false;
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
  let previewReqToken = 0;
  const modalGenAtOpen = modalGeneration;

  const rawArea = document.getElementById("parse-raw-text");
  const modeSel = document.getElementById("parse-mode");
  const stratSel = document.getElementById("parse-strategy");
  const previewBox = document.getElementById("parse-preview-box");
  const previewBtn = document.getElementById("parse-preview-btn");
  const applyBtn = document.getElementById("parse-apply-btn");

  const invalidatePreview = () => {
    previewReqToken += 1;
    cachedPreview = null;
    if (applyBtn) applyBtn.disabled = true;
    if (previewBox) {
      previewBox.innerHTML = "";
      previewBox.classList.add("hidden");
    }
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
    const reqToken = ++previewReqToken;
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
      if (reqToken !== previewReqToken || modalGenAtOpen !== modalGeneration) {
        return;
      }
      cachedPreview = res;
      if (previewBox) {
        previewBox.innerHTML = renderParsedOutlinePreviewHtml(res);
        previewBox.classList.remove("hidden");
      }
      if (applyBtn) applyBtn.disabled = false;
    } catch (err) {
      if (reqToken === previewReqToken && modalGenAtOpen === modalGeneration) {
        showToast(`Parse preview failed: ${err.message}`, "error");
      }
    } finally {
      if (modalGenAtOpen === modalGeneration && document.contains(previewBtn)) {
        previewBtn.disabled = false;
        previewBtn.textContent = orig;
      }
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
  const openToken = ++modalGeneration;
  let templates = state.templates || [];
  let defaultId = "hole_argument";
  try {
    const res = await api.listTemplates();
    if (openToken !== modalGeneration) return;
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

function renderDiagnosticsBodyHtml(diag) {
  const counts = diag.issue_counts || {};
  const totals = diag.totals || {};
  const health = diag.health || "warning";
  const healthMeta = {
    clean: { label: "Argument Chain Clean", cls: "diag-health-clean" },
    warning: { label: "Needs Attention", cls: "diag-health-warning" },
    blocked: { label: "Blocked by Red Accuracy", cls: "diag-health-blocked" },
  };
  const hm = Object.hasOwn(healthMeta, health) ? healthMeta[health] : healthMeta.warning;

  const renderSection = (title, badgeCount, badgeCls, itemsHtml, emptyMsg) => `
    <div class="diag-section">
      <div class="diag-section-head">
        <span class="diag-section-title">${escapeHtml(title)}</span>
        <span class="diag-count-pill ${badgeCount > 0 ? badgeCls : "ok"}">${badgeCount}</span>
      </div>
      ${
        badgeCount > 0
          ? `<div class="diag-items-list">${itemsHtml}</div>`
          : `<div class="diag-empty-ok">${escapeHtml(emptyMsg)}</div>`
      }
    </div>
  `;

  const blockers = diag.accuracy_blockers || [];
  const blockersHtml = blockers
    .map(
      (b) => `
      <div class="diag-item severity-${escapeHtml(b.severity || "yellow")}">
        <div class="diag-item-main">
          <div class="diag-item-head">
            <span class="grade-dot ${escapeHtml(b.severity || "yellow")}"></span>
            <strong>Part ${escapeHtml(b.code)}</strong>
            <span class="diag-tag">${escapeHtml(String(b.severity || "").toUpperCase())}</span>
            ${b.accuracy_stale ? `<span class="diag-tag stale">edited</span>` : ""}
          </div>
          <div class="diag-item-text">${escapeHtml(b.accuracy_summary || b.job || "")}</div>
        </div>
        <button class="btn btn-light diag-jump-btn" type="button" data-diag-jump-part="${
          b.part_id
        }">Jump</button>
      </div>`
    )
    .join("");

  const overBudget = diag.over_budget_parts || [];
  const overHtml = overBudget
    .map(
      (p) => `
      <div class="diag-item">
        <div class="diag-item-main">
          <div class="diag-item-head">
            <strong>Part ${escapeHtml(p.code)}</strong>
            <span class="diag-tag warn">${p.sentence_count} sentences (+${p.excess_sentences} over 3)</span>
          </div>
          <div class="diag-item-text">${escapeHtml(p.job || p.draft_excerpt || "")}</div>
        </div>
        <button class="btn btn-light diag-jump-btn" type="button" data-diag-jump-part="${
          p.part_id
        }">Jump</button>
      </div>`
    )
    .join("");

  const staleParts = diag.stale_accuracy_parts || [];
  const staleHtml = staleParts
    .map(
      (p) => `
      <div class="diag-item">
        <div class="diag-item-main">
          <div class="diag-item-head">
            <span class="grade-dot ${escapeHtml(p.accuracy_status || "ungraded")}"></span>
            <strong>Part ${escapeHtml(p.code)}</strong>
            <span class="diag-tag">${
              p.reason === "edited_since_grade" ? "Hash dirty since last grade" : "Never graded"
            }</span>
          </div>
          <div class="diag-item-text">${escapeHtml(p.job || "(no job stated)")}</div>
        </div>
        <button class="btn btn-light diag-jump-btn" type="button" data-diag-jump-part="${
          p.part_id
        }">Jump</button>
      </div>`
    )
    .join("");

  const unverified = diag.unverified_quote_parts || [];
  const unverifiedHtml = unverified
    .map((p) => {
      const qList = (p.unverified_quotes || [])
        .map(
          (q) =>
            `<div class="diag-quote-line"><span class="quote-badge ${escapeHtml(
              q.status || "unverified"
            )}">${escapeHtml(String(q.status || "unverified").replace(/_/g, " "))}</span> &ldquo;${escapeHtml(
              (q.quote || "").slice(0, 95)
            )}${(q.quote || "").length > 95 ? "…" : ""}&rdquo;</div>`
        )
        .join("");
      return `
        <div class="diag-item">
          <div class="diag-item-main">
            <div class="diag-item-head">
              <strong>Part ${escapeHtml(p.code)}</strong>
              <span class="diag-tag warn">${p.unverified_count}/${p.total_quotes} quote(s) unverified</span>
            </div>
            ${qList}
          </div>
          <button class="btn btn-light diag-jump-btn" type="button" data-diag-jump-part="${
            p.part_id
          }">Jump</button>
        </div>`;
    })
    .join("");

  const incompleteParas = diag.incomplete_paragraphs || [];
  const incompleteHtml = incompleteParas
    .map(
      (p) => `
      <div class="diag-item">
        <div class="diag-item-main">
          <div class="diag-item-head">
            <strong>&para; ${escapeHtml(p.code)}</strong>
            <span class="diag-tag">${escapeHtml(String(p.rollup_state || "not_started").replace(/_/g, " "))}</span>
            <span class="diag-meta-muted">${p.satisfied_parts}/${p.total_parts} satisfied &middot; ${
        p.drafted_parts
      }/${p.total_parts} drafted</span>
          </div>
          <div class="diag-item-text">${escapeHtml(p.job || p.section_title || "")}</div>
        </div>
        ${
          p.first_part_id
            ? `<button class="btn btn-light diag-jump-btn" type="button" data-diag-jump-part="${p.first_part_id}">Jump</button>`
            : ""
        }
      </div>`
    )
    .join("");

  return `
    <div class="diag-summary-banner ${hm.cls}">
      <div>
        <div class="diag-health-label">${escapeHtml(hm.label)}</div>
        <div class="diag-totals-line">
          ${totals.sections || 0} Sections &middot; ${totals.paragraphs || 0} Paragraphs &middot;
          ${totals.drafted_parts || 0}/${totals.parts || 0} Drafted Parts &middot;
          ${totals.green_parts || 0} Green / ${totals.yellow_parts || 0} Yellow / ${
    totals.red_parts || 0
  } Red
        </div>
      </div>
      <div class="diag-export-pill ${diag.ready_to_export ? "ready" : "not-ready"}">
        ${diag.ready_to_export ? "Ready to Export" : `${counts.total_issues || 0} Issue(s) Open`}
      </div>
    </div>

    <div class="diag-scroll-body">
      ${renderSection(
        "Red & Yellow Accuracy Blockers",
        blockers.length,
        (counts.red_blockers || 0) > 0 ? "danger" : "warn",
        blockersHtml,
        "No Red or Yellow accuracy blockers."
      )}
      ${renderSection(
        "Parts Over 3-Sentence Budget",
        overBudget.length,
        "warn",
        overHtml,
        "All Parts stay within the 1–3 sentence target."
      )}
      ${renderSection(
        "Stale / Ungraded Drafted Parts",
        staleParts.length,
        "warn",
        staleHtml,
        "All drafted Parts match their latest frontier accuracy hash."
      )}
      ${renderSection(
        "Direct Quotations Lacking Verified PDF Library Matches",
        unverified.length,
        "warn",
        unverifiedHtml,
        "No unverified direct quotations detected."
      )}
      ${renderSection(
        "Paragraphs with Incomplete Job Rollup",
        incompleteParas.length,
        "warn",
        incompleteHtml,
        "All Paragraphs satisfy their stated Paragraph Job."
      )}
    </div>
  `;
}

export async function openDiagnosticsModal() {
  const paper = state.currentPaper;
  if (!paper) {
    showToast("Open or create a paper to inspect argument-chain diagnostics.", "info");
    return;
  }
  const paperId = paper.id;

  showModalHtml(`
    <div class="modal-header">
      <h2 class="modal-title">Argument-Chain Diagnostics &mdash; ${escapeHtml(paper.title)}</h2>
      <button class="icon-btn" type="button" data-modal-close>&times;</button>
    </div>
    <div id="diagnostics-modal-body" class="diag-loading-state">
      Analyzing sentence budgets, accuracy hashes, direct quotes, and paragraph rollups&hellip;
    </div>
    <div class="modal-footer">
      <button id="diag-refresh-btn" class="btn btn-light" type="button">Refresh</button>
      <button id="diag-sweep-btn" class="btn btn-primary" type="button">Grade Stale Parts</button>
      <button class="btn btn-light" type="button" data-modal-close>Close</button>
    </div>
  `);

  const modalGenAtOpen = modalGeneration;

  const loadDiagnostics = async () => {
    const bodyEl = document.getElementById("diagnostics-modal-body");
    try {
      await flushPendingAutosaves();
      const diag = await api.getPaperDiagnostics(paperId);
      if (modalGenAtOpen !== modalGeneration) return;
      if (bodyEl) {
        bodyEl.className = "diag-modal-body";
        bodyEl.innerHTML = renderDiagnosticsBodyHtml(diag);
      }
    } catch (err) {
      if (modalGenAtOpen !== modalGeneration) return;
      if (bodyEl) {
        bodyEl.innerHTML = `<div class="diag-error">${escapeHtml(err.message)}</div>`;
      }
      showToast(`Diagnostics failed: ${err.message}`, "error");
    }
  };

  await loadDiagnostics();

  const bodyContainer = document.getElementById("diagnostics-modal-body");
  bodyContainer?.addEventListener("click", (ev) => {
    const jumpBtn = ev.target.closest("[data-diag-jump-part]");
    if (jumpBtn) {
      const partId = Number(jumpBtn.dataset.diagJumpPart);
      closeModal();
      modalCallbacks.onJumpToPart(partId);
    }
  });

  document.getElementById("diag-refresh-btn")?.addEventListener("click", async (ev) => {
    const btn = ev.currentTarget;
    btn.disabled = true;
    try {
      await loadDiagnostics();
    } finally {
      if (modalGenAtOpen === modalGeneration && document.contains(btn)) btn.disabled = false;
    }
  });

  document.getElementById("diag-sweep-btn")?.addEventListener("click", async (ev) => {
    const btn = ev.currentTarget;
    btn.disabled = true;
    const orig = btn.textContent;
    btn.textContent = "Grading…";
    try {
      await modalCallbacks.onRunSweep(paperId);
      if (modalGenAtOpen === modalGeneration) {
        await loadDiagnostics();
      }
    } finally {
      if (modalGenAtOpen === modalGeneration && document.contains(btn)) {
        btn.disabled = false;
        btn.textContent = orig;
      }
    }
  });
}

export function attachModalEvents() {
  const backdrop = document.getElementById("modal-backdrop");
  if (!backdrop) return;
  backdrop.addEventListener("mousedown", (ev) => {
    pointerDownOnBackdrop = ev.target === backdrop;
  });
  backdrop.addEventListener("click", (ev) => {
    if (ev.target.closest("[data-modal-close]")) {
      closeModal();
      return;
    }
    if (ev.target === backdrop && pointerDownOnBackdrop) {
      closeModal();
    }
    pointerDownOnBackdrop = false;
  });
  window.addEventListener("keydown", (ev) => {
    if (backdrop.classList.contains("hidden")) return;
    if (ev.key === "Escape") {
      ev.preventDefault();
      ev.stopImmediatePropagation();
      closeModal();
      return;
    }
    if (ev.key === "Tab") {
      const card = document.getElementById("modal-card");
      const focusables = getModalFocusableElements(card);
      if (focusables.length === 0) {
        ev.preventDefault();
        return;
      }
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      if (ev.shiftKey && (document.activeElement === first || !card.contains(document.activeElement))) {
        ev.preventDefault();
        last.focus();
      } else if (!ev.shiftKey && document.activeElement === last) {
        ev.preventDefault();
        first.focus();
      }
    }
  });
}
