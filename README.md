# Gloss

Outline-driven academic philosophy writing environment.

Gloss turns a structured three-tier philosophical outline — **Sections** (each with an explicit argumentative job), **Paragraphs** (each with an explicit argumentative job and live job rollup), and **Parts** (1–3 sentence writing boxes, each with an explicit job and a concrete generated example) — directly into a live manuscript editor, paired with:

- **PDF Library MCP integration** (OAuth 2.1 + PKCE + Streamable HTTP `/mcp`) to browse, search, read pages, inspect concordances, verify direct quotations, and attach reading extracts scoped to the Paper, Section, Paragraph, or Part.
- **Real-time Part coaching** via a fast BYOK model over Server-Sent Events (SSE) as each sentence or clause is written, showing what else the Part needs to accomplish its job.
- **Hourly frontier accuracy checks** grading each drafted Part **Red**, **Yellow**, or **Green** against cascaded reading materials, with content-hash deduplication and persistent evaluation history.
- **Non-destructive Part Revision Snapshots** automatically capturing prior `draft_text` before Split, Merge, AI example adoption, and accuracy sweeps, with one-click non-destructive restore.
- **Coherent Section & Paper Batch Example Generation** passing sibling Part jobs/examples and enclosing Section paragraph structure so generated 1–3 sentence examples flow cleanly across each paragraph and section.
- **Paper Argument-Chain Diagnostics** auditing a paper deterministically (zero LLM calls) for Parts over 3 sentences, dirty/ungraded drafted Parts, unverified direct quotations, Red/Yellow accuracy blockers, and Paragraphs with incomplete rollup.
- **Zero-dependency architecture**: Python 3.11+ standard library backend (SQLite + `http.server`) and zero-build ES2022 browser frontend, with Clean & Annotated Markdown, standalone LaTeX (`.tex`), and JSON export.

---

## Requirements & Quickstart

- **Python**: 3.11 or newer (standard library only — no `pip install`, no virtual environment, and no Node.js build step required).
- **Browser**: Any modern browser supporting ES2022 modules.

Launch Gloss from the repository root:

```bash
python3 -m gloss
```

By default, Gloss binds to `http://127.0.0.1:8765`, initializes a SQLite database (`gloss.db`) and a `0600` secrets file (`secrets.json`) inside `$XDG_DATA_HOME/gloss` (or `~/.local/share/gloss`), seeds a built-in philosophy outline if the database is empty, and starts the background hourly frontier accuracy scheduler.

Open `http://127.0.0.1:8765` in your browser to start writing.

### Local Storage & Security Defaults

- **Data directory**: Created with `0700` permissions outside the repository tree (`$XDG_DATA_HOME/gloss` or `~/.local/share/gloss`, overridable via `--data-dir` or `GLOSS_DATA_DIR`).
- **Database (`gloss.db`) & secrets (`secrets.json`)**: Stored with `0600` permissions (SQLite WAL sidecars are also tightened to `0600`). API keys, PDF Library passwords, Bearer tokens, and OAuth tokens are stored exclusively in `secrets.json`, masked in all API responses, and redacted from error messages and logs.
- **Local-only protection**: Gloss binds to loopback (`127.0.0.1`) by default, enforces `Host`/`Origin` and `Content-Type` CSRF checks on mutating API calls, and warns on `stderr` if bound to a non-loopback address because Gloss has no built-in multi-user authentication.

---

## CLI Flags & Environment Variables

Run `python3 -m gloss --help` to inspect all command-line options:

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--host HOST` | `127.0.0.1` | Interface to bind (supports IPv4 and IPv6, e.g. `::1`). Emits a security warning if bound to a non-loopback interface. |
| `--port PORT` | `8765` | TCP port to bind (`0`–`65535`; use `0` to pick an ephemeral port). |
| `--data-dir DIR` | `$XDG_DATA_HOME/gloss` or `~/.local/share/gloss` | Directory for `gloss.db` and `secrets.json`. Can also be set via `GLOSS_DATA_DIR`. |
| `--db PATH` | `<data-dir>/gloss.db` | Explicit SQLite database file path override (supports `:memory:` for ephemeral runs). Can also be set via `GLOSS_DB_PATH`. |
| `--no-scheduler` | `false` | Disable the background hourly frontier accuracy scheduler (manual sweeps remain available in the UI and API). |
| `--no-seed` | `false` | Do not seed the built-in philosophy outline when the database is empty. |
| `--quiet` | `false` | Suppress startup banner and per-request HTTP access logs. |

Example custom launch:

```bash
python3 -m gloss --host 127.0.0.1 --port 8770 --data-dir ~/gloss-data --no-scheduler
```

---

## PDF Library MCP OAuth 2.1 Setup

Gloss integrates natively with a Streamable HTTP PDF Library MCP server (protocol version `2025-03-26`, e.g. `Allegedly-Ian/Library`) over `http://` or `https://`.

### Configuring in Settings

1. Click **Settings** in the top bar and scroll to **PDF Library (MCP + OAuth 2.1)**.
2. Enter your **PDF Library Base URL** (for example `https://library.example.org` — trailing slashes and `/mcp` suffixes are normalized automatically).
3. Provide **either**:
   - **Library Password** (recommended for OAuth 2.1 PKCE): Gloss automatically runs OAuth 2.1 authorization server metadata discovery (`/.well-known/oauth-authorization-server`), Dynamic Client Registration (`/register`) with redirect URI `http://127.0.0.1/gloss/oauth/callback`, PKCE `S256` authorization and `/login` submission, and `/token` exchange. Access and refresh tokens are stored in `secrets.json` (`0600`) and refreshed automatically when expiring.
   - **Bearer Token Override** (optional): If your MCP gateway expects a static Bearer token instead of OAuth 2.1 login, paste it into the Bearer Token field.
4. Click **Save Settings**, then **Connect & Verify** (`POST /api/library/connect`) to verify OAuth/MCP handshake and list available documents.

> **Security note**: Changing the PDF Library Base URL automatically clears stale credentials from the previous host, and OAuth redirects are strictly validated against same-origin / non-downgrade rules so tokens and passwords are never forwarded cross-origin.

### MCP Tools & Scoped Reading Extracts

Once connected, open the **Readings** drawer (or use **Suggest Readings** / **Verify Quotes** directly on any Part card) to use:

- `list_documents` & `get_document_info` — Browse indexed PDFs and page counts.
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
- **Hourly Scheduler Controls**: Toggle `scheduler_enabled` and set `scheduler_interval_seconds` (default `3600`, minimum `60`, maximum `86400`) in Settings. Saving unrelated settings does not reset the hourly countdown timer. Only drafted Parts whose content/job/readings hash has changed since `last_graded_hash` are re-graded.
- **Secret Handling**: Leaving an API key or masked placeholder (`••••••••1234`) unchanged preserves the stored key; submitting an explicit empty string clears it.

---

## Core Wave-3 Writing & Verification Features

### 1. Non-Destructive Part Revision Snapshots

Gloss maintains a `part_revisions` table (additive SQLite migration to schema version `4`) that automatically snapshots a Part's prior `draft_text` and `job_snapshot` before destructive or automated changes:

- **Split** (`split`), **Merge** (`merge` & `merge_absorbed`, rebinding absorbed revisions onto the surviving Part), **AI Example Adoption** (`example_adoption`), **Accuracy Sweeps / Checks** (`accuracy_sweep` / `accuracy_check`), and **Pre-Restore Backups** (`pre_restore`).
- Open the **Revisions** drawer on any Part card to save a manual snapshot, inspect timestamps/sentence counts/reason badges, or click **Restore** (`POST /api/parts/{id}/revisions/{rev_id}/restore`) — restoring automatically snapshots the current live draft first so nothing is ever lost.
- Click **Adopt Example** (`POST /api/parts/{id}/adopt-example`) inside a Part's Example panel to snapshot the current draft and copy the generated example into the draft box.

### 2. Coherent Section & Paper Batch Example Generation

- Use **Gen Examples** (missing only, `only_missing=true` by default) or **Regen All** (`only_missing=false`) at the Section header (`POST /api/sections/{id}/generate-examples`) or Paper header (`POST /api/papers/{id}/generate-examples`).
- Each generated 1–3 sentence example receives the paper thesis, section job, enclosing section paragraph structure, and sibling Part jobs and examples so examples maintain argumentative continuity across paragraphs and sections without duplicating neighboring Parts.

### 3. Paper Argument-Chain Diagnostics

- Click **Diagnostics** in the top bar or press `Alt+D` (`GET /api/papers/{id}/diagnostics`) for an instant zero-LLM structural audit reporting overall `health` (`clean`, `warning`, or `blocked`), `ready_to_export`, and five actionable categories with direct **Jump** links to each Part:
  1. **Over 3-Sentence Budget**: Parts exceeding the 1–3 sentence limit.
  2. **Stale / Ungraded Drafts**: Drafted Parts whose hash is dirty since `last_graded_hash` (or never graded).
  3. **Unverified Direct Quotations**: Direct quotes (`>= 20` characters) lacking an `exact` or `near` PDF Library verification match.
  4. **Red / Yellow Accuracy Blockers**: Parts flagged `red` or `yellow` by frontier grading (Red sorted first).
  5. **Incomplete Paragraph Rollups**: Paragraphs whose `job_rollup` state is not yet `satisfied`.

---

## Keyboard Shortcuts

All shortcuts work across Linux, Windows, and macOS (using physical key codes for `Alt`/`Option` combinations so macOS dead keys and special characters do not interfere):

| Shortcut | Scope | Action |
| :--- | :--- | :--- |
| `Alt+ArrowDown` | Outline / Split view | Jump focus to the next Part draft box across paragraphs and sections |
| `Alt+ArrowUp` | Outline / Split view | Jump focus to the previous Part draft box across paragraphs and sections |
| `Ctrl+Enter` / `Cmd+Enter` | Outline / Split view | Trigger immediate SSE fast coaching on the focused Part |
| `Alt+E` (`Option+E` on macOS) | Outline / Split view | Toggle the Example drawer on the focused Part |
| `Alt+F` (`Option+F` on macOS) | Global (with active paper) | Toggle Focus Mode (dimming sibling boxes and pinning the Paragraph context header) |
| `Alt+D` (`Option+D` on macOS) | Global (with active paper) | Open the Paper Argument-Chain Diagnostics modal |
| `Escape` | Global | Close an open modal first, else close the focused Readings drawer, else exit Focus Mode |

---

## Running Tests & Verification

All tests run offline using Python's `unittest` framework, temporary directories via `tempfile.TemporaryDirectory()`, and built-in mock HTTP/MCP/LLM servers (no live API keys or network access required):

```bash
# 1. Bytecode compile check across backend and tests
python3 -m compileall -q gloss tests

# 2. Full unit, integration, migration, security, and UI-contract test suite
python3 -m unittest discover -s tests -p 'test_*.py' -v
```

If Node.js is installed in your environment, you can also run an ES2022 syntax check on all frontend modules:

```bash
for f in gloss/static/js/*.js; do node --check "$f"; done
```
