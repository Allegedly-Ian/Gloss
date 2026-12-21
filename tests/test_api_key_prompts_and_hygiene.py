"""Regression tests for secret-scanner hygiene, ephemeral/persistent keys, CLI prompt, and browser key setup."""

from __future__ import annotations

import io
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from typing import Any
from unittest import mock

from gloss.__main__ import build_arg_parser, prompt_for_missing_api_keys
from gloss.config import ConfigStore, resolve_data_paths
from gloss.db import Database
from gloss.server import STATIC_DIR
from tests.helpers import MockLLMServer, RunningGlossServer

REPO_ROOT = Path(__file__).resolve().parent.parent


def _build_secret_scanner_patterns() -> list[tuple[str, re.Pattern[str]]]:
    """Construct secret-scanner regexes via concatenation so the test file contains no literal prefixes."""
    gh_union = "|".join(
        [
            "g" + "hp",
            "g" + "ho",
            "g" + "hu",
            "g" + "hs",
            "g" + "hr",
            "github_" + "pat",
        ]
    )
    return [
        ("google_api_key", re.compile(("AI" + "za") + r"[0-9A-Za-z_-]{8,}")),
        ("sk_prefix_key", re.compile(("s" + "k-") + r"[0-9A-Za-z_-]{4,}")),
        ("github_token", re.compile(rf"(?:{gh_union})_[0-9A-Za-z_]{{8,}}")),
        ("gateway_token", re.compile(("lm" + "t_") + r"[0-9A-Za-z_-]{8,}")),
    ]


class _FakeStream(io.StringIO):
    def __init__(self, *, is_tty: bool) -> None:
        super().__init__()
        self._is_tty = is_tty

    def isatty(self) -> bool:
        return self._is_tty


class SecretHygieneRegressionTests(unittest.TestCase):
    def test_repository_contains_zero_secret_scanner_patterns(self) -> None:
        patterns = _build_secret_scanner_patterns()

        # Sanity-check that each constructed scanner pattern matches synthetic tokens
        synthetic_samples = {
            "google_api_key": ("AI" + "za") + "SyTestToken1234",
            "sk_prefix_key": ("s" + "k-") + "test1234",
            "github_token": ("g" + "hp") + "_1234567890",
            "gateway_token": ("lm" + "t_") + "abcdefgh1234",
        }
        for name, rx in patterns:
            self.assertIsNotNone(rx.search(synthetic_samples[name]), f"Pattern {name} failed self-check")
        gh_rx = dict(patterns)["github_token"]
        self.assertIsNotNone(gh_rx.search(("github_" + "pat") + "_1234567890"))

        # Scan all source files in gloss/, tests/, README.md, and package.json (no git commands)
        candidate_files: list[Path] = []
        for root_dir in (REPO_ROOT / "gloss", REPO_ROOT / "tests"):
            for dirpath, dirnames, filenames in os.walk(root_dir):
                dirnames[:] = sorted(d for d in dirnames if d not in ("__pycache__", ".git", "node_modules"))
                for fn in sorted(filenames):
                    if fn.endswith((".pyc", ".pyo")):
                        continue
                    candidate_files.append(Path(dirpath) / fn)
        for root_file in ("README.md", "package.json"):
            p = REPO_ROOT / root_file
            if p.is_file():
                candidate_files.append(p)

        self.assertGreaterEqual(len(candidate_files), 25)
        violations: list[str] = []
        for path in candidate_files:
            try:
                content = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            rel = path.relative_to(REPO_ROOT)
            for lineno, line in enumerate(content.splitlines(), start=1):
                for name, rx in patterns:
                    if rx.search(line):
                        violations.append(f"{rel}:{lineno} matched {name}")

        self.assertEqual(violations, [], f"Secret-scanner patterns detected: {violations}")


class EphemeralAndPersistentKeyTests(unittest.TestCase):
    def test_config_store_and_http_ephemeral_vs_persistent_keys_and_readiness_fields(self) -> None:
        ephem_key = "mock-gem-ephem-7711"
        persist_oai_key = "mock-oai-persist-8822"
        fail_secret_mode = {"fail": False}

        def responder(
            provider: str,
            model: str,
            headers: dict[str, str],
            body: dict[str, Any],
        ) -> Any:
            if fail_secret_mode["fail"]:
                return 500, json.dumps({"error": f"Upstream echoed {ephem_key}"})
            return json.dumps(
                {
                    "job_state": "partial",
                    "fulfilled": ["Draft started."],
                    "what_else_to_write": ["Complete the premise."],
                    "sentence_note": "1 of 3 sentences.",
                }
            )

        with (
            tempfile.TemporaryDirectory(prefix="gloss-ephem-http-") as td,
            MockLLMServer(responder=responder) as llm_srv,
        ):
            data_dir = Path(td)
            secrets_path = data_dir / "secrets.json"

            with RunningGlossServer(
                enable_scheduler=False, seed_if_empty=True, data_dir=data_dir
            ) as srv:
                # 1. Fresh state: both slots unconfigured -> needs_api_key_prompt is True
                st0, pub0 = srv.request_json("GET", "/api/settings")
                self.assertEqual(st0, 200)
                self.assertFalse(pub0["frontier_configured"])
                self.assertFalse(pub0["fast_configured"])
                self.assertTrue(pub0["needs_api_key_prompt"])
                self.assertFalse(pub0["ephemeral_only"])

                # Reject non-boolean persist strictly with 400
                st_bad, err_bad = srv.request_json(
                    "PUT",
                    "/api/settings",
                    {"api_keys": {"gemini": ephem_key}, "persist": "no"},
                )
                self.assertEqual(st_bad, 400)
                self.assertEqual(err_bad["code"], "validation_error")

                # 2. Save ephemeral (session-only) Gemini key: persist=False
                st1, pub1 = srv.request_json(
                    "PUT",
                    "/api/settings",
                    {
                        "frontier": {
                            "provider": "gemini",
                            "model": "gemini-2.5-pro",
                            "base_url": llm_srv.base_url,
                        },
                        "fast": {
                            "provider": "gemini",
                            "model": "gemini-2.5-flash",
                            "base_url": llm_srv.base_url,
                        },
                        "api_keys": {"gemini": ephem_key},
                        "persist": False,
                    },
                )
                self.assertEqual(st1, 200)
                self.assertTrue(pub1["frontier_configured"])
                self.assertTrue(pub1["fast_configured"])
                self.assertFalse(pub1["needs_api_key_prompt"])
                self.assertTrue(pub1["providers"]["gemini"]["has_key"])
                self.assertTrue(pub1["providers"]["gemini"]["ephemeral"])
                self.assertFalse(pub1["providers"]["gemini"]["persisted"])
                self.assertTrue(pub1["providers"]["gemini"]["masked_key"].endswith("7711"))
                self.assertNotIn(ephem_key, json.dumps(pub1))

                # Ephemeral key MUST NOT appear on disk in secrets.json
                disk_raw = secrets_path.read_text(encoding="utf-8")
                self.assertNotIn(ephem_key, disk_raw)
                self.assertEqual(json.loads(disk_raw)["api_keys"]["gemini"], "")

                # Unrelated update (and masked echo) keeps ephemeral key in memory and off disk
                st1b, pub1b = srv.request_json(
                    "PUT",
                    "/api/settings",
                    {
                        "scheduler_interval_seconds": 1800,
                        "api_keys": {"gemini": pub1["providers"]["gemini"]["masked_key"]},
                    },
                )
                self.assertEqual(st1b, 200)
                self.assertTrue(pub1b["providers"]["gemini"]["has_key"])
                self.assertTrue(pub1b["providers"]["gemini"]["ephemeral"])
                self.assertNotIn(ephem_key, secrets_path.read_text(encoding="utf-8"))

                # Ephemeral key actively powers LLM calls AND is redacted on upstream errors
                _, papers = srv.request_json("GET", "/api/papers")
                paper_id = papers["papers"][0]["id"]
                _, tree = srv.request_json("GET", f"/api/papers/{paper_id}")
                part_id = tree["sections"][0]["paragraphs"][0]["parts"][0]["id"]

                st_coach, coach_res = srv.request_json(
                    "POST",
                    f"/api/parts/{part_id}/coach",
                    {"draft_text": "Leibniz Equivalence identifies diffeomorphic models.", "seq": 1},
                )
                self.assertEqual(st_coach, 200)
                self.assertEqual(coach_res["coach_feedback"]["job_state"], "partial")

                fail_secret_mode["fail"] = True
                st_err, err_res = srv.request_json(
                    "POST",
                    f"/api/parts/{part_id}/coach",
                    {"draft_text": "Trigger error redaction check.", "seq": 2},
                )
                self.assertGreaterEqual(st_err, 400)
                self.assertNotIn(ephem_key, json.dumps(err_res))

                # 3. Switch frontier to OpenAI without key -> frontier_configured=False, fast_configured=True, needs_api_key_prompt=True
                st2, pub2 = srv.request_json(
                    "PUT",
                    "/api/settings",
                    {"frontier": {"provider": "openai", "model": "gpt-4.1"}},
                )
                self.assertEqual(st2, 200)
                self.assertFalse(pub2["frontier_configured"])
                self.assertTrue(pub2["fast_configured"])
                self.assertTrue(pub2["needs_api_key_prompt"])

                # 4. Save OpenAI key persistently (default persist=True) -> written with 0600 mode
                st3, pub3 = srv.request_json(
                    "PUT",
                    "/api/settings",
                    {"api_keys": {"openai": persist_oai_key}, "persist": True},
                )
                self.assertEqual(st3, 200)
                self.assertTrue(pub3["frontier_configured"])
                self.assertTrue(pub3["fast_configured"])
                self.assertFalse(pub3["needs_api_key_prompt"])
                self.assertFalse(pub3["providers"]["openai"]["ephemeral"])
                self.assertTrue(pub3["providers"]["openai"]["persisted"])
                self.assertEqual(stat.S_IMODE(secrets_path.stat().st_mode), 0o600)
                disk_after = json.loads(secrets_path.read_text(encoding="utf-8"))
                self.assertEqual(disk_after["api_keys"]["openai"], persist_oai_key)
                self.assertEqual(disk_after["api_keys"]["gemini"], "")

            # 5. Restart over the same data_dir: persisted OpenAI survives, ephemeral Gemini is gone!
            with RunningGlossServer(
                enable_scheduler=False, seed_if_empty=False, data_dir=data_dir
            ) as srv2:
                st_r, pub_r = srv2.request_json("GET", "/api/settings")
                self.assertEqual(st_r, 200)
                self.assertTrue(pub_r["frontier_configured"])
                self.assertFalse(pub_r["fast_configured"])
                self.assertTrue(pub_r["needs_api_key_prompt"])
                self.assertTrue(pub_r["providers"]["openai"]["has_key"])
                self.assertFalse(pub_r["providers"]["gemini"]["has_key"])

    def test_ephemeral_only_mode_blocks_disk_writes_even_when_persist_true(self) -> None:
        key_val = "mock-gem-memonly-4455"
        with tempfile.TemporaryDirectory(prefix="gloss-ephem-only-") as td:
            data_dir = Path(td)
            secrets_path = data_dir / "secrets.json"
            with RunningGlossServer(
                enable_scheduler=False,
                seed_if_empty=False,
                ephemeral_only=True,
                data_dir=data_dir,
            ) as srv:
                st0, pub0 = srv.request_json("GET", "/api/settings")
                self.assertEqual(st0, 200)
                self.assertTrue(pub0["ephemeral_only"])
                self.assertTrue(pub0["needs_api_key_prompt"])

                st1, pub1 = srv.request_json(
                    "PUT",
                    "/api/settings",
                    {"api_keys": {"gemini": key_val}, "persist": True},
                )
                self.assertEqual(st1, 200)
                self.assertTrue(pub1["frontier_configured"])
                self.assertTrue(pub1["fast_configured"])
                self.assertFalse(pub1["needs_api_key_prompt"])
                self.assertTrue(pub1["providers"]["gemini"]["ephemeral"])
                self.assertFalse(pub1["providers"]["gemini"]["persisted"])
                self.assertNotIn(key_val, json.dumps(pub1))

                # secrets.json must not exist or must not contain the key
                if secrets_path.exists():
                    self.assertNotIn(key_val, secrets_path.read_text(encoding="utf-8"))


class InteractiveCliPromptTests(unittest.TestCase):
    def _make_store(
        self, td: str, *, ephemeral_only: bool = False
    ) -> tuple[Database, ConfigStore, Path]:
        _, db_path, secrets_path = resolve_data_paths(data_dir=td)
        db = Database(db_path)
        cfg = ConfigStore(db, secrets_path, ephemeral_only=ephemeral_only)
        return db, cfg, secrets_path

    def test_cli_prompt_skips_non_tty_no_prompt_quiet_and_already_configured(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gloss-cli-skip-") as td:
            db, cfg, _ = self._make_store(td)
            try:
                called = {"count": 0}

                def fail_if_called(prompt: str) -> str:
                    called["count"] += 1
                    raise AssertionError(f"getpass should not have been called: {prompt}")

                # Non-TTY stdin or stdout -> never prompts
                out = _FakeStream(is_tty=False)
                self.assertEqual(
                    prompt_for_missing_api_keys(
                        cfg,
                        in_stream=_FakeStream(is_tty=False),
                        out_stream=out,
                        getpass_fn=fail_if_called,
                    ),
                    {},
                )
                self.assertEqual(
                    prompt_for_missing_api_keys(
                        cfg,
                        in_stream=_FakeStream(is_tty=True),
                        out_stream=_FakeStream(is_tty=False),
                        getpass_fn=fail_if_called,
                    ),
                    {},
                )

                # TTY with --no-prompt or --quiet -> never prompts
                self.assertEqual(
                    prompt_for_missing_api_keys(
                        cfg,
                        no_prompt=True,
                        in_stream=_FakeStream(is_tty=True),
                        out_stream=_FakeStream(is_tty=True),
                        getpass_fn=fail_if_called,
                    ),
                    {},
                )
                self.assertEqual(
                    prompt_for_missing_api_keys(
                        cfg,
                        quiet=True,
                        in_stream=_FakeStream(is_tty=True),
                        out_stream=_FakeStream(is_tty=True),
                        getpass_fn=fail_if_called,
                    ),
                    {},
                )

                # Already configured active slots -> never prompts even on TTY
                cfg.update_settings({"api_keys": {"gemini": "mock-gem-already-1234"}}, persist=False)
                self.assertEqual(
                    prompt_for_missing_api_keys(
                        cfg,
                        in_stream=_FakeStream(is_tty=True),
                        out_stream=_FakeStream(is_tty=True),
                        getpass_fn=fail_if_called,
                    ),
                    {},
                )
                self.assertEqual(called["count"], 0)
            finally:
                db.close()

    def test_cli_prompt_tty_persist_ephemeral_enter_skip_and_eof(self) -> None:
        # 1. Enter to skip leaves keys unconfigured
        with tempfile.TemporaryDirectory(prefix="gloss-cli-tty-skip-") as td:
            db, cfg, secrets_path = self._make_store(td)
            try:
                out = _FakeStream(is_tty=True)
                prompts_seen: list[str] = []

                def fake_getpass(p: str) -> str:
                    prompts_seen.append(p)
                    return ""

                res = prompt_for_missing_api_keys(
                    cfg,
                    in_stream=_FakeStream(is_tty=True),
                    out_stream=out,
                    getpass_fn=fake_getpass,
                )
                self.assertEqual(res, {})
                self.assertEqual(len(prompts_seen), 1)  # Deduplicated for frontier & fast sharing gemini
                self.assertTrue(cfg.get_public_settings()["needs_api_key_prompt"])
                self.assertEqual(json.loads(secrets_path.read_text(encoding="utf-8"))["api_keys"]["gemini"], "")
            finally:
                db.close()

        # 2. Split providers: persist first ("Y"), session-only second ("n"), mask output (no raw leak)
        with tempfile.TemporaryDirectory(prefix="gloss-cli-tty-split-") as td:
            db, cfg, secrets_path = self._make_store(td)
            try:
                cfg.update_settings(
                    {
                        "frontier": {"provider": "openai", "model": "gpt-4.1"},
                        "fast": {"provider": "anthropic", "model": "claude-3-5-haiku-latest"},
                    }
                )
                oai_key = "mock-oai-tty-persist-1122"
                ant_key = "mock-ant-tty-session-3344"
                secret_answers = iter([oai_key, ant_key])
                persist_answers = iter(["", "n"])
                out = _FakeStream(is_tty=True)

                res = prompt_for_missing_api_keys(
                    cfg,
                    in_stream=_FakeStream(is_tty=True),
                    out_stream=out,
                    getpass_fn=lambda _p: next(secret_answers),
                    input_fn=lambda _p: next(persist_answers),
                )
                self.assertEqual(res, {"openai": True, "anthropic": False})
                pub = cfg.get_public_settings()
                self.assertFalse(pub["needs_api_key_prompt"])
                self.assertTrue(pub["frontier_configured"])
                self.assertTrue(pub["fast_configured"])
                self.assertTrue(pub["providers"]["openai"]["persisted"])
                self.assertTrue(pub["providers"]["anthropic"]["ephemeral"])

                # Raw keys MUST NEVER appear in CLI stdout output
                out_text = out.getvalue()
                self.assertNotIn(oai_key, out_text)
                self.assertNotIn(ant_key, out_text)
                self.assertIn("1122", out_text)
                self.assertIn("3344", out_text)

                disk = json.loads(secrets_path.read_text(encoding="utf-8"))
                self.assertEqual(disk["api_keys"]["openai"], oai_key)
                self.assertEqual(disk["api_keys"]["anthropic"], "")
            finally:
                db.close()

        # 3. --ephemeral-keys mode stores in memory without prompting [Y/n] and never writes key to disk
        with tempfile.TemporaryDirectory(prefix="gloss-cli-tty-ephem-") as td:
            db, cfg, secrets_path = self._make_store(td, ephemeral_only=True)
            try:
                gem_key = "mock-gem-tty-ephem-5566"
                out = _FakeStream(is_tty=True)

                def fail_input(_p: str) -> str:
                    raise AssertionError("Should not prompt for persistence in --ephemeral-keys mode")

                with (
                    mock.patch("sys.stdin", _FakeStream(is_tty=True)),
                    mock.patch("sys.stdout", out),
                    mock.patch("gloss.__main__.getpass.getpass", return_value=gem_key),
                ):
                    res = prompt_for_missing_api_keys(
                        cfg,
                        ephemeral_keys=True,
                        input_fn=fail_input,
                    )
                self.assertEqual(res, {"gemini": False})
                self.assertFalse(cfg.get_public_settings()["needs_api_key_prompt"])
                self.assertNotIn(gem_key, out.getvalue())
                if secrets_path.exists():
                    self.assertNotIn(gem_key, secrets_path.read_text(encoding="utf-8"))
            finally:
                db.close()

        # 4. EOFError from getpass exits prompt gracefully
        with tempfile.TemporaryDirectory(prefix="gloss-cli-tty-eof-") as td:
            db, cfg, _ = self._make_store(td)
            try:
                out = _FakeStream(is_tty=True)

                def raise_eof(_p: str) -> str:
                    raise EOFError()

                res = prompt_for_missing_api_keys(
                    cfg,
                    in_stream=_FakeStream(is_tty=True),
                    out_stream=out,
                    getpass_fn=raise_eof,
                )
                self.assertEqual(res, {})
            finally:
                db.close()

    def test_cli_flags_and_subprocess_ephemeral_keys_non_blocking(self) -> None:
        parser = build_arg_parser()
        parsed = parser.parse_args(["--no-prompt", "--ephemeral-keys", "--port", "0"])
        self.assertTrue(parsed.no_prompt)
        self.assertTrue(parsed.ephemeral_keys)

        with tempfile.TemporaryDirectory(prefix="gloss-cli-subproc-ephem-") as tmpdir:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "gloss",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "0",
                    "--data-dir",
                    tmpdir,
                    "--ephemeral-keys",
                ],
                cwd=str(REPO_ROOT),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert proc.stdout is not None
                startup_line = proc.stdout.readline().strip()
                m = re.search(r"http://(127\.0\.0\.1:\d+)", startup_line)
                self.assertIsNotNone(m, f"Unexpected startup output: {startup_line}")
                assert m is not None
                addr = m.group(1)

                with urllib.request.urlopen(f"http://{addr}/api/settings", timeout=5.0) as resp:
                    self.assertEqual(resp.getcode(), 200)
                    pub = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(pub["ephemeral_only"])
                    self.assertTrue(pub["needs_api_key_prompt"])
                    self.assertFalse(pub["frontier_configured"])
                    self.assertFalse(pub["fast_configured"])

                proc.send_signal(signal.SIGTERM)
                self.assertEqual(proc.wait(timeout=5.0), 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3.0)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()


class ApiKeySetupUiAndDocsContractTests(unittest.TestCase):
    def test_browser_prompt_modal_topbar_button_routing_and_readme_contracts(self) -> None:
        js_dir = STATIC_DIR / "js"
        index_html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        app_css = (STATIC_DIR / "css" / "app.css").read_text(encoding="utf-8")
        modals_js = (js_dir / "modals.js").read_text(encoding="utf-8")
        app_js = (js_dir / "app.js").read_text(encoding="utf-8")
        editor_js = (js_dir / "editor.js").read_text(encoding="utf-8")
        wb_js = (js_dir / "workbench_helpers.js").read_text(encoding="utf-8")
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")

        # Topbar Set API Key button
        self.assertIn('id="api-key-status-btn"', index_html)
        self.assertIn("Set API Key", index_html)
        self.assertIn(".btn-key-warning", app_css)
        self.assertIn(".key-persist-fieldset", app_css)

        # Focused API Key Setup modal in modals.js
        for token in (
            "export async function openApiKeyPromptModal(",
            "API Key Setup",
            'id="key-prompt-provider"',
            'id="key-prompt-input"',
            'type="password"',
            "Remember locally on this machine (0600)",
            "Session only (in memory)",
            "Skip for now (outline only)",
            "buildApiKeySetupPatch",
            "resolveApiKeyPromptContext",
        ):
            self.assertIn(token, modals_js)

        # Startup auto-open, topbar click, and missing_api_key routing in app.js & editor.js
        for token in (
            "openApiKeyPromptModal",
            "needsApiKeySetup",
            "syncApiKeyStatusButton",
            'document.getElementById("api-key-status-btn")',
            'openApiKeyPromptModal({ reason: "startup" })',
        ):
            self.assertIn(token, app_js)
        self.assertGreaterEqual(app_js.count('err.code === "missing_api_key"'), 3)
        self.assertNotRegex(
            app_js,
            r'if\s*\(\s*err\.code\s*===\s*"missing_api_key"\s*\)\s*\{[^}]*openSettingsModal\(',
        )

        for token in (
            "onOpenApiKeyPrompt",
            'data-action="open-api-key-prompt"',
            'err.code === "missing_api_key"',
            "callbacks.onOpenApiKeyPrompt(",
        ):
            self.assertIn(token, editor_js)

        for token in (
            "export function needsApiKeySetup(",
            "export function resolveApiKeyPromptContext(",
            "export function buildApiKeySetupPatch(",
        ):
            self.assertIn(token, wb_js)

        # README documentation coverage
        for token in (
            "--no-prompt",
            "--ephemeral-keys",
            "API Key Setup",
            "Set API Key",
            "Remember locally on this machine (0600)",
            "Session only (in memory)",
            "Skip for now (outline only)",
            "needs_api_key_prompt",
            "frontier_configured",
            "fast_configured",
            "persist",
        ):
            self.assertIn(token, readme, f"README.md missing expected documentation token: {token}")


if __name__ == "__main__":
    unittest.main()
