# Gloss

Outline-driven academic philosophy writing environment.

Gloss turns a structured three-tier philosophical outline — **Sections** (each with an explicit argumentative job), **Paragraphs** (each with an explicit argumentative job and live job rollup), and **Parts** (1–3 sentence writing boxes, each with an explicit job and a concrete generated example) — directly into a live manuscript editor, paired with:

- **PDF Library MCP integration** (OAuth 2.1 + PKCE + Streamable HTTP `/mcp`) to browse, search, read pages, inspect concordances, auto-suggest passages (`POST /api/parts/{id}/suggest-readings`), verify direct quotations (`POST /api/parts/{id}/verify-quotes`), and attach reading extracts scoped to the Paper, Section, Paragraph, or Part.
- **Real-time Part coaching & Paragraph rollup** via a fast BYOK model over Server-Sent Events (`POST /api/parts/{id}/coach/stream`, with automatic JSON fallback to `/coach`) as each sentence or clause is written, paired with Paragraph job-fulfillment rollup (`POST /api/paragraphs/{id}/rollup`).
- **Hourly frontier accuracy checks & Sweep Preview** grading each drafted Part **Red**, **Yellow**, or **Green** against cascaded reading materials, with content-hash deduplication, zero-LLM dirty/cached Sweep Preview (`GET /api/papers/{id}/accuracy-preview`), and persistent evaluation history (`GET /api/parts/{id}/evaluations`).
- **Split-Screen Writing Workbench & Focus Mode** pairing outline boxes side-by-side (`Alt+S`) with a live synchronized manuscript or Pinned PDF Library Reading (`Alt+R`) for one-click page-aware quote insertion, plus Readiness Filters and distraction-free Focus Mode (`Alt+F`).
- **Structured Outline Tooling & Non-Destructive Revisions**: 3 built-in physics-to-metaphysics templates (`Templates`), Markdown/JSON import, Raw-Outline Parser (`Parse Notes`, `POST /api/papers/{id}/parse-outline`), atomic Split/Merge/Bridge & cross-paragraph Move, Paper duplication, and automatic `part_revisions` snapshots with non-destructive restore.
- **Coherent Section & Paper Batch Example Generation** passing sibling Part jobs/examples and enclosing Section paragraph structure so generated 1–3 sentence examples flow cleanly across each paragraph and section.
- **Paper Argument-Chain Diagnostics** auditing a paper deterministically (zero LLM calls) for Parts over 3 sentences, dirty/ungraded drafted Parts, unverified direct quotations, Red/Yellow accuracy blockers, and Paragraphs with incomplete rollup.
- **Zero-dependency browser edition**: Python 3.11+ standard library backend (SQLite + `http.server`) and zero-build ES2022 browser frontend, with Clean & Annotated Markdown, standalone LaTeX (`.tex`), and JSON export.

---

## Windows desktop (x64)

1. Extract **Gloss-Windows-x64.zip** using **Extract All**. Keep the files together.
2. Open the extracted **Gloss** folder and double-click **Gloss.exe**. No terminal, Python install, or separate browser tab is needed. You can create a shortcut to the EXE.
3. Choose **Skip for now (outline only)** to write without a model key. Open the **•••** menu at the top right for papers, views, readings, exports, and settings. **Paper details & tools** contains the author, thesis, example generation and deletion controls.

The portable app targets Windows 10/11 x64 with .NET Framework 4.8 and the [Microsoft Edge WebView2 Evergreen Runtime](https://developer.microsoft.com/microsoft-edge/webview2/). Both are normally present on updated systems. The build is unsigned; Windows may show an unknown-publisher warning. Use only a copy from a source you trust.

The desktop window starts its own loopback service on a free port, waits for pending autosaves on normal close, and stops the service. It uses the same database location as the browser edition: normally `%USERPROFILE%\.local\share\gloss`, outside the program folder. The same environment overrides apply. **Do not run both editions on the same papers at once.** Back up this folder with Gloss closed; it can contain credentials. Windows uses inherited folder permissions, not Unix `0600` modes. Remembered keys are stored unencrypted; use session-only storage on a shared computer. WebView2's separate browser profile lives under `%LOCALAPPDATA%\Gloss\WebView2`.

### Working in the outline

- Edit the paper title, section titles, jobs and drafts in place. **Tools** beside a section, paragraph or part reveals its actions.
- Click the **−** beside a heading or anywhere along its thread line to fold the branch. **+** reopens it. Tab to the heading and press **Space** or **Enter** for the same action.
- Closing a section keeps its paragraphs' and parts' fold choices. Jumping to a part opens just the path to that draft. Folds last while the paper is open, survive structural edits and never change the manuscript or export.
- Use the sidebar icon to hide the navigator. The bottom bar shows autosave and sweep status. **Escape** closes the command menu and returns focus to its button.

### Building the Windows ZIP

From a clean source checkout with Python 3.11+ and the .NET SDK (8 or later) on PATH, run `python desktop/build.py`. This downloads checksum-pinned CPython for Windows, WebView2 SDK components and .NET Framework reference assemblies, cross-compiles the x64 host and writes `dist/Gloss-Windows-x64.zip`. Only the desktop build needs these extra tools. No local data files should be placed in the source directories.

On Windows, `python desktop/smoke.py dist/Gloss-Windows-x64.zip` checks the embedded interpreter, HTTP assets, edit, stop and restart against disposable data. Run `./desktop/window-smoke.ps1 dist/Gloss-Windows-x64.zip` in PowerShell to open the actual application and check window shutdown on an idle desktop with no other Gloss instance. For optional real-browser tests, install Playwright in a test environment, run `python -m playwright install chromium`, then `python -m tests.browser_workspace`.

## Requirements & Quickstart (browser edition)

- **Python**: 3.11 or newer (standard library only — no `pip install`, no virtual environment, and no Node.js build step required).
- **Browser**: Any modern browser supporting ES2022 modules.

Launch Gloss from the repository root:

```bash
python3 -m gloss
```

By default, Gloss binds to `http://127.0.0.1:8765`, initializes a SQLite database (`gloss.db`) and a `0600` secrets file (`secrets.json`) inside `$XDG_DATA_HOME/gloss` (or `~/.local/share/gloss`), seeds a built-in philosophy outline if the database is empty, and starts the background hourly frontier accuracy scheduler.

When launching Gloss interactively in a terminal (`stdin` and `stdout` are TTYs) and an active model slot lacks an API key, Gloss offers a masked startup prompt (`getpass`) so you can paste a key immediately (choosing local `0600` storage or session-only memory storage) or press **Enter** to skip. Non-TTY/piped launches, `--no-prompt`, and `--quiet` skip the terminal prompt automatically and never block.

Open `http://127.0.0.1:8765` in your browser to start writing. If an active model slot still lacks an API key, Gloss automatically opens a focused **API Key Setup** modal where you can choose a provider, paste a masked key, pick **Remember locally on this machine (0600)** or **Session only (in memory)**, or click **Skip for now (outline only)** — and **Set API Key** stays available in the **•••** menu (and opens on demand whenever an AI action reports `missing_api_key`) until active slots are configured.

### Local Storage & Security Defaults (permission modes are for Unix)

- **Data directory**: Created with `0700` permissions outside the repository tree (`$XDG_DATA_HOME/gloss` or `~/.local/share/gloss`, overridable via `--data-dir` or `GLOSS_DATA_DIR`).
- **`--db` / `GLOSS_DB_PATH` without `--data-dir` / `GLOSS_DATA_DIR`**: In `resolve_data_paths()`, passing a file-backed `--db` (or `GLOSS_DB_PATH`) without an explicit `--data-dir` / `GLOSS_DATA_DIR` derives the data directory (where `secrets.json` is stored) from the resolved parent directory of `--db`. If that parent directory already existed (for example `/tmp` or `$HOME`), Gloss preserves its existing directory permissions instead of running `chmod 0700` on it; if Gloss creates the parent directory, it sets `0700`. Passing `--db :memory:` (or `GLOSS_DB_PATH=:memory:`) without `--data-dir` / `GLOSS_DATA_DIR` keeps SQLite in memory while storing `secrets.json` in the default `$XDG_DATA_HOME/gloss` (or `~/.local/share/gloss`, `0700`) directory. When both `--data-dir` and `--db` are passed, `secrets.json` is placed inside `--data-dir` (`0700`) and SQLite uses `--db`.
- **Database (`gloss.db`) & secrets (`secrets.json`)**: Stored with `0600` permissions (SQLite WAL sidecars are also tightened to `0600`). API keys, PDF Library passwords, Bearer tokens, and OAuth tokens are stored exclusively in `secrets.json`, masked in all API responses, and redacted from error messages and logs.
- **Local-only protection**: Gloss binds to loopback (`127.0.0.1`) by default, enforces `Host`/`Origin` and `Content-Type` CSRF checks on mutating API calls, and warns on `stderr` if bound to a non-loopback address because Gloss has no built-in multi-user authentication.

---

## CLI Flags & Environment Variables

Run `python3 -m gloss --help` to inspect all command-line options:

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--host HOST` | `127.0.0.1` | Interface to bind (supports IPv4 and IPv6, e.g. `::1`). Emits a security warning if bound to a non-loopback interface. |
| `--port PORT` | `8765` | TCP port to bind (`0`–`65535`; use `0` to pick an ephemeral port). |
| `--data-dir DIR` | `$XDG_DATA_HOME/gloss` or `~/.local/share/gloss` (or parent of file-backed `--db`) | Directory for `gloss.db` and `secrets.json`. Can also be set via `GLOSS_DATA_DIR`. If omitted while a file-backed `--db`/`GLOSS_DB_PATH` is set, `resolve_data_paths()` derives `data_dir` from `--db`'s parent directory without tightening permissions on a pre-existing directory. |
| `--db PATH` | `<data-dir>/gloss.db` | Explicit SQLite database file path override (supports `:memory:` for ephemeral runs, which falls back to the XDG data directory for `secrets.json` when `--data-dir` is omitted). Can also be set via `GLOSS_DB_PATH`. |
| `--no-scheduler` | `false` | Disable the background hourly frontier accuracy scheduler (manual sweeps remain available in the UI and API). |
| `--no-seed` | `false` | Do not seed the built-in philosophy outline when the database is empty. |
| `--no-prompt` | `false` | Skip the interactive TTY startup prompt for missing LLM API keys (non-TTY runs never prompt). |
| `--ephemeral-keys` | `false` | Keep entered API keys in memory for the current session only (never write API keys to `secrets.json`). |
| `--quiet` | `false` | Suppress startup prompts, startup banner, and per-request HTTP access logs. |

Example custom launch:

```bash
python3 -m gloss --host 127.0.0.1 --port 8770 --data-dir ~/gloss-data --no-scheduler
```

---

## PDF Library MCP OAuth 2.1 Setup

Gloss integrates natively with a Streamable HTTP PDF Library MCP server (protocol version `2025-03-26`, e.g. `Allegedly-Ian/Library`) over `http://` or `https://`.

### Configuring in Settings

1. Choose **••• → Settings** and scroll to **PDF Library MCP Server (OAuth 2.1 + PKCE)**.
2. Enter your **Library Server Base URL** (for example `https://library.example.org` — trailing slashes and `/mcp` suffixes are normalized automatically).
3. Provide **either**:
   - **Library Password** (recommended for OAuth 2.1 PKCE): Gloss automatically runs OAuth 2.1 authorization server metadata discovery (`/.well-known/oauth-authorization-server`), Dynamic Client Registration (`/register`) with redirect URI `http://127.0.0.1/gloss/oauth/callback`, PKCE `S256` authorization and `/login` submission, and `/token` exchange. Access and refresh tokens are stored in `secrets.json` (`0600`) and refreshed automatically when expiring.
   - **Direct Bearer Access Token Override** (optional): If your MCP gateway expects a static Bearer token instead of OAuth 2.1 login, paste it into the Direct Bearer Access Token Override field.
4. Click **Save & Test PDF Library Connection** (`POST /api/library/connect`) to save credentials and verify the OAuth/MCP handshake (or **Save Settings** to save without probing immediately).

> **Security note**: Changing the Library Server Base URL automatically clears stale credentials from the previous host, and OAuth redirects are strictly validated against same-origin / non-downgrade rules so tokens and passwords are never forwarded cross-origin.

### MCP Tools & Scoped Reading Extracts

Once connected, open the **Readings** drawer (or use **Suggest Readings** / **Verify Quotes** directly on any Part card) to use:

- `list_documents` & `document_info` — Browse indexed PDFs, metadata, and page counts.
- `search` & `concordance` — Search across the library or find exact occurrences within a document.
- `read_pages` — Pull printed or PDF page ranges and attach them as extracts.
- `verify_quote` — Check direct quotations (`>= 20` characters) against attached documents with zero LLM calls, displaying inline **Exact**, **Near**, or **Not Found** badges.

Attached extracts cascade downward across four scopes (**Paper → Section → Paragraph → Part**), so frontier accuracy checks and footnote exports automatically see every reading in scope for a Part.

---

## BYOK LLM Configuration (Frontier Accuracy vs. Real-Time Fast Coaching)

Gloss uses a **Bring Your Own Key (BYOK)** two-slot architecture so you can pair a stronger frontier model for hourly exegetical accuracy grading with a low-latency model for live sentence-by-sentence coaching.

Open **Settings** (or `PUT /api/settings`) to configure:

| Slot | Purpose | Default Provider & Model |
| :--- | :--- | :--- |
| **Frontier Accuracy (`frontier`)** | Hourly background accuracy sweeps (`Red`/`Yellow`/`Green`) and manual **Grade Accuracy** checks against cascaded readings | `gemini` / `gemini-2.5-pro` |
| **Fast Real-Time Coach (`fast`)** | Live SSE coaching triggered as you finish sentences or press `Ctrl/Cmd+Enter`, plus Paragraph job-rollup synthesis | `gemini` / `gemini-2.5-flash` |
| **Example Generation (`example_slot`)** | Single-Part and coherent Section/Paper batch 1–3 sentence example generation (`fast` or `frontier`; falls back to the other configured slot if needed) | `fast` |

### Supported Providers & Built-In Presets

| Provider Key | Provider | Default Base URL | Frontier Presets | Fast Presets |
| :--- | :--- | :--- | :--- | :--- |
| `gemini` | Google Gemini | `https://generativelanguage.googleapis.com` | `gemini-2.5-pro`, `gemini-2.5-flash` | `gemini-2.5-flash`, `gemini-2.5-flash-lite` |
| `anthropic` | Anthropic Claude | `https://api.anthropic.com` | `claude-opus-4-1`, `claude-sonnet-4-0` | `claude-3-5-haiku-latest`, `claude-sonnet-4-0` |
| `openai` | OpenAI / Compatible | `https://api.openai.com` | `gpt-4.1`, `o3` | `gpt-4.1-mini`, `gpt-4.1-nano` |

- **Custom Base URLs**: Each slot accepts an optional `http://` or `https://` `base_url` override (for OpenAI-compatible gateways or proxies; trailing `/v1` or `/v1beta` segments are normalized automatically).
- **Hourly Scheduler Controls**: Toggle `scheduler_enabled` and set `scheduler_interval_seconds` (default `3600`, minimum `1`) in Settings. Saving unrelated settings does not reset the hourly countdown timer or tear down an active MCP session. Only drafted Parts whose content/job/readings hash has changed since `last_graded_hash` are re-graded.
- **Secret Handling & Ephemeral Keys**: Leaving an API key or masked placeholder (`••••••••1234`) unchanged preserves the current key; submitting an explicit empty string clears it. `PUT /api/settings` accepts an optional `persist` boolean (default `true`): `persist: true` writes API keys to `secrets.json` (`0600`), while `persist: false` (or launching Gloss with `--ephemeral-keys`) keeps API keys strictly in process memory for the current session without writing them to disk. `GET /api/settings` exposes `frontier_configured`, `fast_configured`, `needs_api_key_prompt`, and `ephemeral_only` (with all secrets masked) so the browser UI can prompt automatically on startup or via **••• → Set API Key**.

---

## Core Writing, Verification & Workbench Features

### 1. Split-Screen Writing Workbench, Pinned Reading & Structural Editing

- **Split View (`Alt+S`) & Pinned Reading (`Alt+R`)**: Draft Parts on the left while viewing either a synchronized **Live Manuscript** (active-Part highlight and click-to-focus reverse sync) or a **Pinned Reading** extract on the right with one-click page-aware quote insertion (selected span or whole passage).
- **Templates, Import & Raw-Outline Parser**: Choose from 3 built-in physics-to-metaphysics templates (`Templates`), import Markdown/JSON outlines (`Import`), or paste unstructured notes into **Parse Notes** (`POST /api/papers/{id}/parse-outline`) for deterministic or AI preview-and-apply conversion into Sections, Paragraphs, and Parts.
- **Part Structural Edits, Readiness Filters & Focus Mode**: Split a Part at cursor or sentence boundary (`POST /api/parts/{id}/split`), merge adjacent Parts (`POST /api/parts/{id}/merge`) while preserving readings/evaluations/revisions, insert bridge Parts (`POST /api/parts/{id}/insert-bridge`), filter & jump by readiness state, or enter distraction-free **Focus Mode** (`Alt+F`) with a pinned Paragraph context header.

### 2. Non-Destructive Part Revision Snapshots

Gloss maintains a `part_revisions` table (additive SQLite migration to schema version `4`) that automatically snapshots a Part's prior `draft_text` and `job_snapshot` before destructive or automated changes:

- **Split** (`split`), **Merge** (`merge` & `merge_absorbed`, rebinding absorbed revisions onto the surviving Part), **AI Example Adoption** (`example_adoption`), **Accuracy Sweeps / Checks** (`accuracy_sweep` / `accuracy_check`), and **Pre-Restore Backups** (`pre_restore`).
- Open the **Revisions** drawer on any Part card to save a manual snapshot, inspect timestamps/sentence counts/reason badges, or click **Restore** (`POST /api/parts/{id}/revisions/{rev_id}/restore`) — restoring automatically snapshots the current live draft first so nothing is ever lost.
- Click **Adopt Example** (`POST /api/parts/{id}/adopt-example`) inside a Part's Example panel to snapshot the current draft and copy the generated example into the draft box.

### 3. Coherent Section & Paper Batch Example Generation

- Use **Gen Examples** (missing only, `only_missing=true` by default) or **Regen All** (`only_missing=false`) under Section **Tools** (`POST /api/sections/{id}/generate-examples`) or **••• → Paper details & tools** (`POST /api/papers/{id}/generate-examples`).
- Each generated 1–3 sentence example receives the paper thesis, section job, enclosing section paragraph structure, and sibling Part jobs and examples so examples maintain argumentative continuity across paragraphs and sections without duplicating neighboring Parts.

### 4. Paper Argument-Chain Diagnostics

- Choose **••• → Diagnostics** or press `Alt+D` (`GET /api/papers/{id}/diagnostics`) for an instant zero-LLM structural audit reporting overall `health` (`clean`, `warning`, or `blocked`), `ready_to_export`, and five actionable categories with direct **Jump** links to each Part:
  1. **Over 3-Sentence Budget**: Parts exceeding the 1–3 sentence limit.
  2. **Stale / Ungraded Drafts**: Drafted Parts whose hash is dirty since `last_graded_hash` (or never graded).
  3. **Unverified Direct Quotations**: Direct quotes (`>= 20` characters) lacking an `exact` or `near` PDF Library verification match.
  4. **Red / Yellow Accuracy Blockers**: Parts flagged `red` or `yellow` by frontier grading (Red sorted first).
  5. **Incomplete Paragraph Rollups**: Paragraphs whose `job_rollup` state is not yet `satisfied`.

### 5. Accuracy Sweep Preview, Cross-Paragraph Part Reparenting & Paper Duplication

- **Accuracy Sweep Preview (`GET /api/papers/{id}/accuracy-preview`)**: Read-only (zero-LLM, zero-MCP, zero-write) inspection partitioning every Part in a paper disjointly into `dirty_parts` (`modified_since_last_grade` vs `never_graded`), `cached_parts`, and `empty_parts` using the exact predicate of `AccuracyService.evaluate_part()`, returning exact counts, `status_counts`, frontier provider/model/configured state (no secrets), and scheduler status. Hydrated Parts also expose `modified_since_last_grade` directly.
- **Cross-Paragraph Part Reparenting (`POST /api/parts/{id}/move`)**: Accepts optional `paragraph_id` (or `target_paragraph_id` alias) alongside `position` (or `direction` for same-paragraph moves) inside a single atomic transaction. Moving a Part across paragraphs within the same paper preserves its `part_id`, `part_revisions`, `evaluation_runs`, and Part-scoped readings, bumps `coach_seq`, renumbers both source and target siblings contiguously `0..N-1`, and atomically recomputes both `source_paragraph` and `target_paragraph` rollups and `rollup_stale`.
- **Atomic Paper Duplication (`POST /api/papers/{id}/duplicate`)**: Atomically clones a paper's metadata, sections, paragraphs (including rollup fields), parts (resetting `coach_seq=0` while preserving accuracy, quote, and coaching fields), readings across all four scopes (`paper`, `section`, `paragraph`, `part`) with remapped IDs, `evaluation_runs`, and `part_revisions`. Defaults to `<title> (Copy)` when `title` is omitted and rejects blank explicit titles with `400`.

---

## Keyboard Shortcuts

All shortcuts work across Linux, Windows, and macOS (using physical key codes for `Alt`/`Option` combinations so macOS dead keys and special characters do not interfere):

| Shortcut | Scope | Action |
| :--- | :--- | :--- |
| `Alt+ArrowDown` | Outline / Split view | Jump focus to the next Part draft box across paragraphs and sections |
| `Alt+ArrowUp` | Outline / Split view | Jump focus to the previous Part draft box across paragraphs and sections |
| `Ctrl+Enter` / `Cmd+Enter` | Outline / Split view | Trigger immediate SSE fast coaching on the focused Part |
| `Alt+E` (`Option+E` on macOS) | Outline / Split view | Toggle the Example drawer on the focused Part |
| `Alt+S` (`Option+S` on macOS) | Global (with active paper) | Toggle Split View (side-by-side Outline Boxes + Right Companion Pane) |
| `Alt+R` (`Option+R` on macOS) | Global (with active paper) | Toggle Split View Pinned Reading companion pane (switches between Pinned Reading and Live Manuscript) |
| `Alt+F` (`Option+F` on macOS) | Global (with active paper) | Toggle Focus Mode (dimming sibling boxes and pinning the Paragraph context header) |
| `Alt+D` (`Option+D` on macOS) | Global (with active paper) | Open the Paper Argument-Chain Diagnostics modal |
| `ArrowLeft` / `ArrowRight` | View mode & companion tab bars | Navigate between `Outline Boxes` / `Split View` / `Manuscript` tabs or `Live Manuscript` / `Pinned Reading` tabs |
| `Escape` | Global | Close an open modal first, else close the Sweep Preview popover (restoring focus), else close the focused Readings drawer, else close an open Move to Paragraph panel (restoring focus), else exit Focus Mode |

---

## Running Tests & Verification

The core tests run offline using Python's `unittest` framework, temporary directories via `tempfile.TemporaryDirectory()`, and built-in mock HTTP/MCP/LLM servers (no live API keys or network access required):

```bash
# 1. Bytecode compile check across backend and tests
python3 -m compileall -q gloss tests

# 2. Full unit, integration, migration, security, and UI-contract test suite
python3 -m unittest discover -s tests -p 'test_*.py' -v
```

If Node.js is installed in your environment, you can also run an ES2022 syntax check on all frontend modules and execute the built-in `node:test` frontend unit suite (Python `unittest` continues to pass without Node.js installed):

```bash
# 3. ES2022 frontend syntax check (works with or without package.json)
for f in gloss/static/js/*.js; do node --input-type=module --check < "$f" || exit 1; done

# 4. Zero-dependency Node ES-module frontend unit tests
node --test tests/js/*.test.mjs
```
