/**
 * Executable zero-dependency ES2022 unit tests for API Key Setup prompt state,
 * slot readiness evaluation, provider alignment, and local vs session-only patch construction.
 */

import test from "node:test";
import assert from "node:assert/strict";

import {
  needsApiKeySetup,
  resolveApiKeyPromptContext,
  buildApiKeySetupPatch,
} from "../../gloss/static/js/workbench_helpers.js";

function makeSettings(overrides = {}) {
  return {
    frontier: { provider: "gemini", model: "gemini-2.5-pro", base_url: "" },
    fast: { provider: "gemini", model: "gemini-2.5-flash", base_url: "" },
    frontier_configured: false,
    fast_configured: false,
    needs_api_key_prompt: true,
    ephemeral_only: false,
    providers: {
      gemini: {
        has_key: false,
        masked_key: "",
        ephemeral: false,
        persisted: false,
        presets: {
          frontier_models: ["gemini-2.5-pro", "gemini-2.5-flash"],
          fast_models: ["gemini-2.5-flash", "gemini-2.5-flash-lite"],
        },
      },
      anthropic: {
        has_key: false,
        masked_key: "",
        ephemeral: false,
        persisted: false,
        presets: {
          frontier_models: ["claude-opus-4-1", "claude-sonnet-4-0"],
          fast_models: ["claude-3-5-haiku-latest", "claude-sonnet-4-0"],
        },
      },
      openai: {
        has_key: false,
        masked_key: "",
        ephemeral: false,
        persisted: false,
        presets: {
          frontier_models: ["gpt-4.1", "o3"],
          fast_models: ["gpt-4.1-mini", "gpt-4.1-nano"],
        },
      },
    },
    ...overrides,
  };
}

test("needsApiKeySetup inspects needs_api_key_prompt and falls back to slot/provider readiness", () => {
  assert.equal(needsApiKeySetup(null), false);
  assert.equal(needsApiKeySetup(makeSettings()), true);
  assert.equal(
    needsApiKeySetup(
      makeSettings({
        frontier_configured: true,
        fast_configured: true,
        needs_api_key_prompt: false,
      })
    ),
    false
  );
  // Fallback when needs_api_key_prompt is omitted
  assert.equal(
    needsApiKeySetup({
      frontier: { provider: "openai" },
      fast: { provider: "gemini" },
      frontier_configured: true,
      fast_configured: false,
    }),
    true
  );
  assert.equal(
    needsApiKeySetup({
      frontier: { provider: "openai" },
      fast: { provider: "gemini" },
      providers: {
        openai: { has_key: true },
        gemini: { has_key: true },
      },
    }),
    false
  );
});

test("resolveApiKeyPromptContext picks missing slot provider and respects ephemeral_only", () => {
  const fresh = resolveApiKeyPromptContext(makeSettings());
  assert.equal(fresh.defaultProvider, "gemini");
  assert.deepEqual(fresh.missingSlots, ["frontier", "fast"]);
  assert.equal(fresh.needsSetup, true);
  assert.equal(fresh.ephemeralOnly, false);
  assert.equal(fresh.defaultPersist, true);

  // Split providers: frontier configured (openai), fast missing (anthropic)
  const splitSettings = makeSettings({
    frontier: { provider: "openai", model: "gpt-4.1", base_url: "" },
    fast: { provider: "anthropic", model: "claude-3-5-haiku-latest", base_url: "" },
    frontier_configured: true,
    fast_configured: false,
    needs_api_key_prompt: true,
    ephemeral_only: true,
  });
  const splitCtx = resolveApiKeyPromptContext(splitSettings);
  assert.equal(splitCtx.defaultProvider, "anthropic");
  assert.deepEqual(splitCtx.missingSlots, ["fast"]);
  assert.equal(splitCtx.ephemeralOnly, true);
  assert.equal(splitCtx.defaultPersist, false);

  // Explicit slot hint overrides default selection
  const explicitFrontier = resolveApiKeyPromptContext(splitSettings, { slot: "frontier" });
  assert.equal(explicitFrontier.defaultProvider, "openai");
});

test("buildApiKeySetupPatch preserves matching slots, aligns switched unconfigured slots, and enforces ephemeral_only", () => {
  const fresh = makeSettings();

  // Keeping default provider (gemini) preserves existing slot models without rewriting slot configs
  const sameProvPatch = buildApiKeySetupPatch(fresh, {
    provider: "gemini",
    apiKey: "  mock-gem-cred-1010  ",
    persist: true,
  });
  assert.deepEqual(sameProvPatch, {
    api_keys: { gemini: "mock-gem-cred-1010" },
    persist: true,
  });

  // Switching provider on fresh startup aligns both unconfigured slots to chosen provider presets
  const switchedPatch = buildApiKeySetupPatch(fresh, {
    provider: "openai",
    apiKey: "mock-oai-cred-2020",
    persist: false,
  });
  assert.deepEqual(switchedPatch, {
    api_keys: { openai: "mock-oai-cred-2020" },
    persist: false,
    frontier: { provider: "openai", model: "gpt-4.1", base_url: "" },
    fast: { provider: "openai", model: "gpt-4.1-mini", base_url: "" },
  });

  // Split providers: frontier already configured (openai), fast missing (gemini); switching fast to anthropic
  // MUST leave configured frontier untouched!
  const splitSettings = makeSettings({
    frontier: { provider: "openai", model: "o3", base_url: "https://proxy.example.org" },
    fast: { provider: "gemini", model: "gemini-2.5-flash", base_url: "" },
    frontier_configured: true,
    fast_configured: false,
  });
  const fastOnlyPatch = buildApiKeySetupPatch(splitSettings, {
    provider: "anthropic",
    apiKey: "mock-ant-cred-3030",
    persist: true,
    slot: "fast",
  });
  assert.deepEqual(fastOnlyPatch, {
    api_keys: { anthropic: "mock-ant-cred-3030" },
    persist: true,
    fast: { provider: "anthropic", model: "claude-3-5-haiku-latest", base_url: "" },
  });
  assert.equal("frontier" in fastOnlyPatch, false);

  // ephemeral_only=true forces persist=false even if caller requested persist=true
  const ephemPatch = buildApiKeySetupPatch(makeSettings({ ephemeral_only: true }), {
    provider: "gemini",
    apiKey: "mock-gem-cred-4040",
    persist: true,
  });
  assert.equal(ephemPatch.persist, false);
});
