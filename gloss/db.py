"""SQLite persistence layer for Gloss (`Sections -> Paragraphs -> Parts` + Readings + Evaluations)."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .text_metrics import (
    compute_paragraph_rollup_hash,
    compute_part_grade_hash,
    count_academic_sentences,
    extract_direct_quotes,
    split_academic_sentences,
)


class NotFoundError(KeyError):
    """Raised when a requested record does not exist."""


class ValidationError(ValueError):
    """Raised when an input violates domain or referential constraints."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


SCHEMA_VERSION = 4

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS papers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    thesis TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    template_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    job TEXT NOT NULL DEFAULT '',
    position INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sections_paper_pos ON sections(paper_id, position);

CREATE TABLE IF NOT EXISTS paragraphs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    section_id INTEGER NOT NULL REFERENCES sections(id) ON DELETE CASCADE,
    job TEXT NOT NULL DEFAULT '',
    position INTEGER NOT NULL,
    rollup_feedback TEXT,
    rollup_hash TEXT NOT NULL DEFAULT '',
    rollup_checked_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_paragraphs_section_pos ON paragraphs(section_id, position);

CREATE TABLE IF NOT EXISTS parts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    paragraph_id INTEGER NOT NULL REFERENCES paragraphs(id) ON DELETE CASCADE,
    job TEXT NOT NULL DEFAULT '',
    example_text TEXT NOT NULL DEFAULT '',
    draft_text TEXT NOT NULL DEFAULT '',
    sentence_count INTEGER NOT NULL DEFAULT 0,
    position INTEGER NOT NULL,
    accuracy_status TEXT NOT NULL DEFAULT 'ungraded'
        CHECK (accuracy_status IN ('ungraded', 'green', 'yellow', 'red')),
    accuracy_summary TEXT NOT NULL DEFAULT '',
    accuracy_rationale TEXT NOT NULL DEFAULT '',
    accuracy_citations TEXT NOT NULL DEFAULT '[]',
    quote_verifications TEXT NOT NULL DEFAULT '[]',
    quote_verified_at TEXT,
    quote_checked_at TEXT,
    accuracy_checked_at TEXT,
    last_graded_hash TEXT NOT NULL DEFAULT '',
    coach_feedback TEXT,
    coach_seq INTEGER NOT NULL DEFAULT 0,
    coach_checked_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_parts_paragraph_pos ON parts(paragraph_id, position);

CREATE TABLE IF NOT EXISTS readings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    scope_type TEXT NOT NULL CHECK (scope_type IN ('paper', 'section', 'paragraph', 'part')),
    scope_id INTEGER NOT NULL,
    doc_id TEXT NOT NULL,
    doc_title TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL CHECK (kind IN ('pages', 'concordance', 'search')),
    locator TEXT NOT NULL DEFAULT '',
    query_params TEXT NOT NULL DEFAULT '{}',
    content_text TEXT NOT NULL DEFAULT '',
    fetched_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_readings_paper_scope ON readings(paper_id, scope_type, scope_id);

CREATE TABLE IF NOT EXISTS evaluation_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    part_id INTEGER NOT NULL REFERENCES parts(id) ON DELETE CASCADE,
    graded_hash TEXT NOT NULL,
    draft_snapshot TEXT NOT NULL,
    job_snapshot TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('green', 'yellow', 'red')),
    summary TEXT NOT NULL,
    rationale TEXT NOT NULL,
    citations_json TEXT NOT NULL DEFAULT '[]',
    quote_verifications_json TEXT NOT NULL DEFAULT '[]',
    trigger_source TEXT NOT NULL DEFAULT 'manual',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_eval_runs_part ON evaluation_runs(part_id, id DESC);

CREATE TABLE IF NOT EXISTS part_revisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    part_id INTEGER NOT NULL REFERENCES parts(id) ON DELETE CASCADE,
    draft_text TEXT NOT NULL DEFAULT '',
    job_snapshot TEXT NOT NULL DEFAULT '',
    sentence_count INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT 'manual',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_part_revisions_part ON part_revisions(part_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_part_revisions_paper_part ON part_revisions(paper_id, part_id);
"""

SCOPE_ORDER = {"paper": 0, "section": 1, "paragraph": 2, "part": 3}
VALID_SCOPES = frozenset(SCOPE_ORDER.keys())
VALID_READING_KINDS = frozenset({"pages", "concordance", "search"})
_QUOTE_MATCH_RANK: dict[str, int] = {
    "exact": 4,
    "near": 3,
    "not_found": 2,
    "error": 1,
    "unverified": 0,
}


def _validate_optional_int(val: Any, field_name: str) -> int | None:
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValidationError(f"'{field_name}' must be an integer.")
    if val < -(2**63) or val > (2**63 - 1):
        raise ValidationError(f"'{field_name}' is out of 64-bit integer range.")
    return val


def _safe_json_loads(raw: str | None, fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return fallback


def _filter_quote_verifications_for_draft(
    entries: list[Any],
    draft_text: str,
) -> list[dict[str, Any]]:
    """Keep deduplicated quote verifications whose normalized quote appears in `draft_text`."""
    present_quotes = extract_direct_quotes(draft_text, min_length=1)
    if not present_quotes or not entries:
        return []
    present_set = set(present_quotes)
    best_by_quote: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        q_norm = " ".join(str(entry.get("quote") or "").split()).strip()
        if not q_norm or q_norm not in present_set:
            continue
        prev = best_by_quote.get(q_norm)
        if prev is None:
            best_by_quote[q_norm] = entry
        else:
            prev_rank = _QUOTE_MATCH_RANK.get(
                str(prev.get("best_match") or prev.get("match_type") or "").lower(),
                -1,
            )
            cur_rank = _QUOTE_MATCH_RANK.get(
                str(entry.get("best_match") or entry.get("match_type") or "").lower(),
                -1,
            )
            prev_has_loc = bool(str(prev.get("page") or prev.get("locator") or "").strip())
            cur_has_loc = bool(str(entry.get("page") or entry.get("locator") or "").strip())
            if cur_rank > prev_rank or (cur_rank == prev_rank and not prev_has_loc and cur_has_loc):
                best_by_quote[q_norm] = entry
    return [best_by_quote[q] for q in present_quotes if q in best_by_quote]


def compute_paragraph_job_rollup(parts: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute deterministic Paragraph-level job-fulfillment rollup from hydrated Parts."""
    total_parts = len(parts)
    drafted_parts = 0
    coached_parts = 0
    satisfied_parts = 0
    partial_parts = 0
    uncoached_parts = 0
    not_started_parts = 0
    over_budget_parts = 0
    total_sentences = 0
    accuracy_counts = {"green": 0, "yellow": 0, "red": 0, "ungraded": 0}
    remaining_items: list[str] = []
    next_part_id: int | None = None

    for idx, pt in enumerate(parts):
        draft_text = str(pt.get("draft_text") or "")
        has_draft = bool(draft_text.strip())
        if has_draft:
            drafted_parts += 1

        sent_cnt = int(pt.get("sentence_count") or 0)
        total_sentences += sent_cnt
        if sent_cnt > 3:
            over_budget_parts += 1

        acc_st = str(pt.get("accuracy_status") or "ungraded")
        if acc_st in accuracy_counts:
            accuracy_counts[acc_st] += 1
        else:
            accuracy_counts["ungraded"] += 1

        fb = pt.get("coach_feedback")
        raw_state: str | None = None
        if isinstance(fb, dict):
            coached_parts += 1
            if isinstance(fb.get("job_state"), str) and fb["job_state"].strip():
                raw_state = fb["job_state"].strip().lower()
            elif isinstance(fb.get("complete_for_job"), bool):
                raw_state = "satisfied" if fb["complete_for_job"] else ("partial" if has_draft else "not_started")

        if not has_draft:
            part_bucket = "not_started"
            not_started_parts += 1
        elif raw_state == "satisfied":
            part_bucket = "satisfied"
            satisfied_parts += 1
        elif raw_state == "partial":
            part_bucket = "partial"
            partial_parts += 1
        else:
            part_bucket = "uncoached"
            uncoached_parts += 1

        if part_bucket != "satisfied":
            if next_part_id is None and pt.get("id") is not None:
                next_part_id = int(pt["id"])
            if len(remaining_items) < 4:
                hint = ""
                if isinstance(fb, dict):
                    missing = fb.get("what_else_to_write") or fb.get("missing_next") or []
                    if isinstance(missing, list):
                        for entry in missing:
                            if isinstance(entry, str) and entry.strip():
                                hint = entry.strip()
                                break
                if not hint:
                    job_text = str(pt.get("job") or "").strip()
                    hint = job_text if job_text else f"Part {idx + 1} needs prose"
                remaining_items.append(hint)

    if total_parts == 0:
        status = "not_started"
        completion_pct = 0
        drafted_pct = 0
        coverage_ratio = 0.0
        summary = "No parts yet."
    else:
        coverage_ratio = round(satisfied_parts / total_parts, 4)
        completion_pct = int(round((satisfied_parts / total_parts) * 100))
        drafted_pct = int(round((drafted_parts / total_parts) * 100))
        if satisfied_parts == total_parts:
            status = "satisfied"
            summary = f"All {total_parts} parts satisfy their jobs."
        elif drafted_parts == 0:
            status = "not_started"
            summary = f"0/{total_parts} parts drafted."
        else:
            status = "partial"
            summary = f"{satisfied_parts}/{total_parts} parts satisfied · {drafted_parts}/{total_parts} drafted"
        if over_budget_parts > 0:
            summary = f"{summary} · {over_budget_parts} over 3-sentence budget"

    return {
        "status": status,
        "rollup_state": status,
        "total_parts": total_parts,
        "drafted_parts": drafted_parts,
        "coached_parts": coached_parts,
        "satisfied_parts": satisfied_parts,
        "partial_parts": partial_parts,
        "uncoached_parts": uncoached_parts,
        "not_started_parts": not_started_parts,
        "over_budget_parts": over_budget_parts,
        "total_sentences": total_sentences,
        "completion_pct": completion_pct,
        "drafted_pct": drafted_pct,
        "coverage_ratio": coverage_ratio,
        "accuracy_counts": accuracy_counts,
        "remaining_items": remaining_items,
        "remaining_gaps": list(remaining_items),
        "next_part_id": next_part_id,
        "summary": summary,
    }


def _compute_split_draft(
    text: str,
    *,
    sentence_index: int | None = None,
    split_at: int | None = None,
) -> tuple[str, str]:
    """Divide `text` into two non-empty halves by `sentence_index`, `split_at`, or smart midpoint."""
    if sentence_index is not None and split_at is not None:
        raise ValidationError("Specify at most one of 'sentence_index' or 'split_at'.")

    raw = text or ""

    if sentence_index is not None:
        if isinstance(sentence_index, bool) or not isinstance(sentence_index, int):
            raise ValidationError("'sentence_index' must be an integer.")
        sentences = split_academic_sentences(raw)
        if len(sentences) < 2:
            raise ValidationError(
                "Part draft must contain at least 2 sentences to split by 'sentence_index'."
            )
        if sentence_index < 1 or sentence_index >= len(sentences):
            raise ValidationError(
                f"'sentence_index' ({sentence_index}) is out of range; expected 1..{len(sentences) - 1}."
            )
        left = " ".join(sentences[:sentence_index]).strip()
        right = " ".join(sentences[sentence_index:]).strip()
        if not left or not right:
            raise ValidationError("Split must produce two non-empty halves.")
        return left, right

    if split_at is not None:
        if isinstance(split_at, bool) or not isinstance(split_at, int):
            raise ValidationError("'split_at' must be an integer.")
        if split_at <= 0 or split_at >= len(raw):
            raise ValidationError(
                f"'split_at' ({split_at}) is out of range for draft of length {len(raw)}."
            )
        left = raw[:split_at].strip()
        right = raw[split_at:].strip()
        if not left or not right:
            raise ValidationError("'split_at' must divide the draft into two non-empty halves.")
        return left, right

    # Smart midpoint: prefer balanced academic sentence boundary when >= 2 sentences exist.
    sentences = split_academic_sentences(raw)
    if len(sentences) >= 2:
        mid = (len(sentences) + 1) // 2
        return " ".join(sentences[:mid]).strip(), " ".join(sentences[mid:]).strip()

    stripped = raw.strip()
    if not stripped:
        raise ValidationError("Cannot split an empty Part draft.")

    # Single-sentence smart midpoint: look for a clause delimiter near the middle first.
    n = len(stripped)
    half = n / 2.0
    lo = max(1, int(n * 0.2))
    hi = min(n - 1, int(n * 0.8))
    best_cut: int | None = None
    best_dist = float("inf")
    for delim in ("; ", "\u2014 ", " -- ", ": ", ", "):
        start = lo
        while start < hi:
            idx = stripped.find(delim, start, hi)
            if idx == -1:
                break
            cut = idx + len(delim)
            if stripped[:cut].strip() and stripped[cut:].strip():
                dist = abs(cut - half)
                if dist < best_dist:
                    best_dist = dist
                    best_cut = cut
            start = idx + 1
        if best_cut is not None:
            return stripped[:best_cut].strip(), stripped[best_cut:].strip()

    # Fallback: nearest whitespace word boundary to the midpoint.
    ws_positions = [i for i, ch in enumerate(stripped) if ch.isspace()]
    if not ws_positions:
        raise ValidationError("Part draft is too short to split into two non-empty halves.")
    ws_cut = min(ws_positions, key=lambda pos: abs(pos - half))
    left = stripped[:ws_cut].strip()
    right = stripped[ws_cut:].strip()
    if not left or not right:
        raise ValidationError("Part draft is too short to split into two non-empty halves.")
    return left, right


_DB_INIT_REGISTRY_LOCK = threading.Lock()
_DB_INIT_LOCKS: dict[str, threading.RLock] = {}


def _get_db_init_lock(db_path: Path) -> Any:
    raw = str(db_path)
    if raw == ":memory:":
        return nullcontext()
    key = str(db_path.resolve())
    with _DB_INIT_REGISTRY_LOCK:
        lock = _DB_INIT_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _DB_INIT_LOCKS[key] = lock
        return lock


class Database:
    """Thread-safe SQLite access layer using short-lived connections and `BEGIN IMMEDIATE` writes."""

    def __init__(self, db_path: str | Path) -> None:
        self._is_memory = str(db_path) == ":memory:"
        self.db_path = Path(db_path)
        self._memory_conn: sqlite3.Connection | None = None
        self._memory_lock = threading.RLock()
        if not self._is_memory:
            parent_existed = self.db_path.parent.exists()
            self.db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not parent_existed:
                try:
                    os.chmod(self.db_path.parent, 0o700)
                except OSError:
                    pass
        self._initialize()

    def close(self) -> None:
        with self._memory_lock:
            if self._memory_conn is not None:
                try:
                    self._memory_conn.close()
                except Exception:
                    pass
                self._memory_conn = None

    def _open_connection(self) -> sqlite3.Connection:
        if self._is_memory:
            if self._memory_conn is None:
                conn = sqlite3.connect(":memory:", timeout=10.0, isolation_level=None, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys = ON;")
                conn.execute("PRAGMA busy_timeout = 10000;")
                self._memory_conn = conn
            return self._memory_conn
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA busy_timeout = 10000;")
        return conn

    def _chmod_db_files(self, *, include_sidecars: bool = True) -> None:
        if self._is_memory:
            return
        paths = [self.db_path]
        if include_sidecars:
            paths.extend(
                [
                    Path(f"{self.db_path}-wal"),
                    Path(f"{self.db_path}-shm"),
                ]
            )
        for path in paths:
            try:
                if path.exists():
                    os.chmod(path, 0o600)
            except OSError:
                pass

    def _initialize(self) -> None:
        with _get_db_init_lock(self.db_path):
            if not self._is_memory:
                if self.db_path.exists():
                    self._chmod_db_files(include_sidecars=True)
                else:
                    try:
                        fd = os.open(str(self.db_path), os.O_RDWR | os.O_CREAT, 0o600)
                        os.close(fd)
                    except OSError:
                        pass
                    self._chmod_db_files(include_sidecars=True)

            max_attempts = 20
            for attempt in range(max_attempts):
                conn = self._open_connection()
                try:
                    if not self._is_memory:
                        conn.execute("PRAGMA journal_mode = WAL;")
                        conn.execute("PRAGMA synchronous = NORMAL;")
                    conn.executescript(SCHEMA_SQL)
                    conn.execute("PRAGMA foreign_keys = ON;")
                    self._run_migrations(conn)
                    self._chmod_db_files(include_sidecars=True)
                    break
                except sqlite3.OperationalError as exc:
                    msg = str(exc).lower()
                    if attempt + 1 < max_attempts and ("locked" in msg or "busy" in msg):
                        time.sleep(min(0.01 * (1.5**attempt), 0.25))
                        continue
                    raise
                finally:
                    if not self._is_memory:
                        conn.close()
            self._chmod_db_files(include_sidecars=True)

    @staticmethod
    def _ensure_column_conn(
        conn: sqlite3.Connection,
        table: str,
        column: str,
        col_ddl: str,
    ) -> bool:
        """Idempotently add a column to `table` using a `PRAGMA table_info` guard."""
        existing = {
            str(r["name"])
            for r in conn.execute(f"PRAGMA table_info({table});").fetchall()
        }
        if column in existing:
            return False
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_ddl};")
        return True

    @staticmethod
    def _backfill_quote_timestamps_conn(conn: sqlite3.Connection) -> None:
        """Idempotently sync and backfill `quote_verified_at` / `quote_checked_at` on `parts`."""
        conn.execute(
            "UPDATE parts SET quote_checked_at = quote_verified_at "
            "WHERE quote_checked_at IS NULL AND quote_verified_at IS NOT NULL;"
        )
        conn.execute(
            "UPDATE parts SET quote_verified_at = quote_checked_at "
            "WHERE quote_verified_at IS NULL AND quote_checked_at IS NOT NULL;"
        )
        conn.execute(
            "UPDATE parts "
            "SET quote_verified_at = accuracy_checked_at, "
            "    quote_checked_at = accuracy_checked_at "
            "WHERE quote_verified_at IS NULL "
            "  AND quote_checked_at IS NULL "
            "  AND accuracy_checked_at IS NOT NULL "
            "  AND TRIM(COALESCE(quote_verifications, '')) NOT IN ('', '[]');"
        )

    def _run_migrations(self, conn: sqlite3.Connection) -> None:
        """Run additive `PRAGMA user_version` schema migrations inside `BEGIN IMMEDIATE`."""
        current_version = int(conn.execute("PRAGMA user_version;").fetchone()[0])
        if current_version >= SCHEMA_VERSION:
            needs_backfill = conn.execute(
                "SELECT 1 FROM parts "
                "WHERE (quote_checked_at IS NULL AND quote_verified_at IS NOT NULL) "
                "   OR (quote_verified_at IS NULL AND quote_checked_at IS NOT NULL) "
                "   OR ( "
                "        quote_verified_at IS NULL "
                "        AND quote_checked_at IS NULL "
                "        AND accuracy_checked_at IS NOT NULL "
                "        AND TRIM(COALESCE(quote_verifications, '')) NOT IN ('', '[]') "
                "      ) "
                "LIMIT 1;"
            ).fetchone()
            if needs_backfill is None:
                return
            conn.execute("BEGIN IMMEDIATE;")
            try:
                self._backfill_quote_timestamps_conn(conn)
                conn.execute("COMMIT;")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            return

        conn.execute("BEGIN IMMEDIATE;")
        try:
            current_version = int(conn.execute("PRAGMA user_version;").fetchone()[0])
            if current_version >= SCHEMA_VERSION:
                conn.execute("COMMIT;")
                return
            if current_version < 2:
                self._ensure_column_conn(conn, "papers", "template_id", "TEXT NOT NULL DEFAULT ''")
                self._ensure_column_conn(conn, "parts", "quote_verified_at", "TEXT")
            if current_version < 3:
                self._ensure_column_conn(conn, "paragraphs", "rollup_feedback", "TEXT")
                self._ensure_column_conn(conn, "paragraphs", "rollup_hash", "TEXT NOT NULL DEFAULT ''")
                self._ensure_column_conn(conn, "paragraphs", "rollup_checked_at", "TEXT")
                self._ensure_column_conn(conn, "parts", "quote_checked_at", "TEXT")
            if current_version < 4:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS part_revisions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
                        part_id INTEGER NOT NULL REFERENCES parts(id) ON DELETE CASCADE,
                        draft_text TEXT NOT NULL DEFAULT '',
                        job_snapshot TEXT NOT NULL DEFAULT '',
                        sentence_count INTEGER NOT NULL DEFAULT 0,
                        reason TEXT NOT NULL DEFAULT 'manual',
                        created_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_part_revisions_part "
                    "ON part_revisions(part_id, id DESC);"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_part_revisions_paper_part "
                    "ON part_revisions(paper_id, part_id);"
                )
            # Ensure all secondary indexes exist idempotently regardless of starting user_version (e.g. v2 -> v4).
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_eval_runs_paper_part "
                "ON evaluation_runs(paper_id, part_id);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_parts_accuracy_status "
                "ON parts(accuracy_status);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_papers_template_id "
                "ON papers(template_id);"
            )
            self._backfill_quote_timestamps_conn(conn)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
            conn.execute("COMMIT;")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise

    def get_schema_version(self) -> int:
        with self.read_conn() as conn:
            return int(conn.execute("PRAGMA user_version;").fetchone()[0])

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        if self._is_memory:
            with self._memory_lock:
                yield self._open_connection()
            return
        conn = self._open_connection()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        if self._is_memory:
            with self._memory_lock:
                conn = self._open_connection()
                try:
                    conn.execute("BEGIN IMMEDIATE;")
                    yield conn
                    conn.execute("COMMIT;")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK;")
                    raise
            return
        conn = self._open_connection()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            conn.execute("COMMIT;")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------

    def get_all_settings(self) -> dict[str, Any]:
        with self.read_conn() as conn:
            rows = conn.execute("SELECT key, value_json FROM settings").fetchall()
        result: dict[str, Any] = {}
        for row in rows:
            result[row["key"]] = _safe_json_loads(row["value_json"], None)
        return result

    def set_settings(self, items: dict[str, Any]) -> None:
        now = utc_now_iso()
        with self.write_tx() as conn:
            for key, value in items.items():
                conn.execute(
                    """
                    INSERT INTO settings (key, value_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value_json = excluded.value_json,
                        updated_at = excluded.updated_at
                    """,
                    (key, json.dumps(value), now),
                )

    # ------------------------------------------------------------------
    # Internal hydration & sibling renumbering helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _touch_paper(conn: sqlite3.Connection, paper_id: int, now: str) -> None:
        conn.execute("UPDATE papers SET updated_at = ? WHERE id = ?", (now, paper_id))

    @staticmethod
    def _renumber_siblings(
        conn: sqlite3.Connection,
        table: str,
        parent_col: str,
        parent_id: int,
        ordered_ids: list[int],
    ) -> None:
        for idx, row_id in enumerate(ordered_ids):
            conn.execute(
                f"UPDATE {table} SET position = ? WHERE id = ? AND {parent_col} = ?",
                (idx, row_id, parent_id),
            )

    @staticmethod
    def _hydrate_reading_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "paper_id": row["paper_id"],
            "scope_type": row["scope_type"],
            "scope_id": row["scope_id"],
            "doc_id": row["doc_id"],
            "doc_title": row["doc_title"],
            "kind": row["kind"],
            "locator": row["locator"],
            "query_params": _safe_json_loads(row["query_params"], {}),
            "content_text": row["content_text"],
            "fetched_at": row["fetched_at"],
        }

    @staticmethod
    def _hydrate_part_row(
        row: sqlite3.Row,
        cascaded_readings: list[dict[str, Any]],
        *,
        evaluation_count: int = 0,
        revision_count: int = 0,
    ) -> dict[str, Any]:
        draft_text = row["draft_text"] or ""
        job = row["job"] or ""
        last_graded_hash = row["last_graded_hash"] or ""
        accuracy_status = row["accuracy_status"]
        current_hash = compute_part_grade_hash(draft_text, job, cascaded_readings)
        is_nonempty = bool(draft_text.strip())
        accuracy_stale = is_nonempty and (current_hash != last_graded_hash)
        modified_since_last_grade = (
            is_nonempty
            and bool(last_graded_hash)
            and accuracy_status in ("green", "yellow", "red")
            and (current_hash != last_graded_hash)
        )
        row_keys = row.keys()
        raw_verified_at = row["quote_verified_at"] if "quote_verified_at" in row_keys else None
        raw_checked_at = row["quote_checked_at"] if "quote_checked_at" in row_keys else None
        quote_verified_at = raw_verified_at if raw_verified_at is not None else raw_checked_at
        quote_checked_at = raw_checked_at if raw_checked_at is not None else raw_verified_at
        return {
            "id": row["id"],
            "paragraph_id": row["paragraph_id"],
            "job": job,
            "example_text": row["example_text"] or "",
            "draft_text": draft_text,
            "sentence_count": row["sentence_count"],
            "position": row["position"],
            "accuracy_status": accuracy_status,
            "accuracy_summary": row["accuracy_summary"] or "",
            "accuracy_rationale": row["accuracy_rationale"] or "",
            "accuracy_citations": _safe_json_loads(row["accuracy_citations"], []),
            "quote_verifications": _safe_json_loads(row["quote_verifications"], []),
            "quote_verified_at": quote_verified_at,
            "quote_checked_at": quote_checked_at,
            "accuracy_checked_at": row["accuracy_checked_at"],
            "last_graded_hash": last_graded_hash,
            "current_grade_hash": current_hash,
            "accuracy_stale": accuracy_stale,
            "modified_since_last_grade": modified_since_last_grade,
            "evaluation_count": int(evaluation_count),
            "revision_count": int(revision_count),
            "coach_feedback": _safe_json_loads(row["coach_feedback"], None),
            "coach_seq": row["coach_seq"],
            "coach_checked_at": row["coach_checked_at"],
            "effective_readings_count": len(cascaded_readings),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _hydrate_paragraph_row(
        row: sqlite3.Row,
        parts_out: list[dict[str, Any]],
        *,
        include_parts: bool = False,
    ) -> dict[str, Any]:
        row_keys = row.keys()
        para_job = row["job"] or ""
        rollup = compute_paragraph_job_rollup(parts_out)
        rollup_feedback = (
            _safe_json_loads(row["rollup_feedback"], None)
            if "rollup_feedback" in row_keys
            else None
        )
        stored_hash = (row["rollup_hash"] or "") if "rollup_hash" in row_keys else ""
        checked_at = row["rollup_checked_at"] if "rollup_checked_at" in row_keys else None
        current_hash = compute_paragraph_rollup_hash(para_job, parts_out)
        has_drafts = any(bool((pt.get("draft_text") or "").strip()) for pt in parts_out)
        rollup_stale = (has_drafts or rollup_feedback is not None) and (current_hash != stored_hash)
        result: dict[str, Any] = {
            "id": row["id"],
            "section_id": row["section_id"],
            "job": para_job,
            "position": row["position"],
            "job_rollup": rollup,
            "rollup": rollup,
            "rollup_feedback": rollup_feedback,
            "rollup_hash": stored_hash,
            "current_rollup_hash": current_hash,
            "rollup_stale": rollup_stale,
            "rollup_checked_at": checked_at,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        if include_parts:
            result["parts"] = parts_out
        return result

    def _get_part_ancestry_conn(
        self,
        conn: sqlite3.Connection,
        part_id: int,
    ) -> tuple[sqlite3.Row, sqlite3.Row, sqlite3.Row, sqlite3.Row]:
        part = conn.execute("SELECT * FROM parts WHERE id = ?", (part_id,)).fetchone()
        if part is None:
            raise NotFoundError(f"Part {part_id} not found.")
        paragraph = conn.execute(
            "SELECT * FROM paragraphs WHERE id = ?",
            (part["paragraph_id"],),
        ).fetchone()
        if paragraph is None:
            raise NotFoundError(f"Paragraph {part['paragraph_id']} not found.")
        section = conn.execute(
            "SELECT * FROM sections WHERE id = ?",
            (paragraph["section_id"],),
        ).fetchone()
        if section is None:
            raise NotFoundError(f"Section {paragraph['section_id']} not found.")
        paper = conn.execute(
            "SELECT * FROM papers WHERE id = ?",
            (section["paper_id"],),
        ).fetchone()
        if paper is None:
            raise NotFoundError(f"Paper {section['paper_id']} not found.")
        return paper, section, paragraph, part

    def _get_cascaded_readings_conn(
        self,
        conn: sqlite3.Connection,
        paper_id: int,
        section_id: int,
        paragraph_id: int,
        part_id: int,
    ) -> list[dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT * FROM readings
            WHERE paper_id = ?
              AND (
                    (scope_type = 'paper' AND scope_id = ?)
                 OR (scope_type = 'section' AND scope_id = ?)
                 OR (scope_type = 'paragraph' AND scope_id = ?)
                 OR (scope_type = 'part' AND scope_id = ?)
              )
            ORDER BY id ASC
            """,
            (paper_id, paper_id, section_id, paragraph_id, part_id),
        ).fetchall()
        hydrated = [self._hydrate_reading_row(r) for r in rows]
        hydrated.sort(key=lambda item: (SCOPE_ORDER.get(item["scope_type"], 99), item["id"]))
        return hydrated

    def _hydrate_part_conn(self, conn: sqlite3.Connection, part_id: int) -> dict[str, Any]:
        paper, section, paragraph, part = self._get_part_ancestry_conn(conn, part_id)
        readings = self._get_cascaded_readings_conn(
            conn,
            paper["id"],
            section["id"],
            paragraph["id"],
            part["id"],
        )
        cnt_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM evaluation_runs WHERE part_id = ?",
            (part["id"],),
        ).fetchone()
        eval_cnt = int(cnt_row["cnt"]) if cnt_row else 0
        rev_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM part_revisions WHERE part_id = ?",
            (part["id"],),
        ).fetchone()
        rev_cnt = int(rev_row["cnt"]) if rev_row else 0
        return self._hydrate_part_row(
            part,
            readings,
            evaluation_count=eval_cnt,
            revision_count=rev_cnt,
        )

    def _get_paragraph_parts_summary_conn(
        self,
        conn: sqlite3.Connection,
        paragraph_id: int,
    ) -> list[dict[str, Any]]:
        part_rows = conn.execute(
            "SELECT * FROM parts WHERE paragraph_id = ? ORDER BY position ASC, id ASC",
            (paragraph_id,),
        ).fetchall()
        return [
            {
                "id": pt["id"],
                "position": pt["position"],
                "job": pt["job"] or "",
                "draft_text": pt["draft_text"] or "",
                "sentence_count": pt["sentence_count"],
                "accuracy_status": pt["accuracy_status"],
                "coach_feedback": _safe_json_loads(pt["coach_feedback"], None),
            }
            for pt in part_rows
        ]

    def _get_paragraph_rollup_conn(
        self,
        conn: sqlite3.Connection,
        paragraph_id: int,
    ) -> dict[str, Any]:
        parts_for_rollup = self._get_paragraph_parts_summary_conn(conn, paragraph_id)
        return compute_paragraph_job_rollup(parts_for_rollup)

    def get_paragraph_rollup(self, paragraph_id: int) -> dict[str, Any]:
        with self.read_conn() as conn:
            row = conn.execute("SELECT id FROM paragraphs WHERE id = ?", (paragraph_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Paragraph {paragraph_id} not found.")
            return self._get_paragraph_rollup_conn(conn, paragraph_id)

    def get_paragraph_context(self, paragraph_id: int) -> dict[str, Any]:
        """Return full hierarchical context, hydrated Parts, deterministic rollup, and rollup hash."""
        with self.read_conn() as conn:
            paragraph = conn.execute(
                "SELECT * FROM paragraphs WHERE id = ?",
                (paragraph_id,),
            ).fetchone()
            if paragraph is None:
                raise NotFoundError(f"Paragraph {paragraph_id} not found.")
            section = conn.execute(
                "SELECT * FROM sections WHERE id = ?",
                (paragraph["section_id"],),
            ).fetchone()
            if section is None:
                raise NotFoundError(f"Section {paragraph['section_id']} not found.")
            paper = conn.execute(
                "SELECT * FROM papers WHERE id = ?",
                (section["paper_id"],),
            ).fetchone()
            if paper is None:
                raise NotFoundError(f"Paper {section['paper_id']} not found.")

            part_rows = conn.execute(
                "SELECT * FROM parts WHERE paragraph_id = ? ORDER BY position ASC, id ASC",
                (paragraph_id,),
            ).fetchall()
            part_ids = [int(pt["id"]) for pt in part_rows]

            eval_counts: dict[int, int] = {}
            rev_counts: dict[int, int] = {}
            if part_ids:
                ph = ",".join("?" for _ in part_ids)
                for r in conn.execute(
                    f"SELECT part_id, COUNT(*) AS cnt FROM evaluation_runs WHERE part_id IN ({ph}) GROUP BY part_id",
                    part_ids,
                ).fetchall():
                    eval_counts[int(r["part_id"])] = int(r["cnt"])
                for r in conn.execute(
                    f"SELECT part_id, COUNT(*) AS cnt FROM part_revisions WHERE part_id IN ({ph}) GROUP BY part_id",
                    part_ids,
                ).fetchall():
                    rev_counts[int(r["part_id"])] = int(r["cnt"])

            reading_rows = conn.execute(
                """
                SELECT * FROM readings
                WHERE paper_id = ?
                  AND (
                        (scope_type = 'paper' AND scope_id = ?)
                     OR (scope_type = 'section' AND scope_id = ?)
                     OR (scope_type = 'paragraph' AND scope_id = ?)
                  )
                ORDER BY id ASC
                """,
                (paper["id"], paper["id"], section["id"], paragraph_id),
            ).fetchall()
            para_readings = [self._hydrate_reading_row(r) for r in reading_rows]
            para_readings.sort(key=lambda item: (SCOPE_ORDER.get(item["scope_type"], 99), item["id"]))

            part_readings_by_id: dict[int, list[dict[str, Any]]] = {}
            if part_ids:
                ph = ",".join("?" for _ in part_ids)
                pr_rows = conn.execute(
                    f"SELECT * FROM readings WHERE paper_id = ? AND scope_type = 'part' AND scope_id IN ({ph}) ORDER BY id ASC",
                    [paper["id"], *part_ids],
                ).fetchall()
                for r in pr_rows:
                    hyd = self._hydrate_reading_row(r)
                    part_readings_by_id.setdefault(int(hyd["scope_id"]), []).append(hyd)

            hydrated_parts = [
                self._hydrate_part_row(
                    pt,
                    para_readings + part_readings_by_id.get(int(pt["id"]), []),
                    evaluation_count=eval_counts.get(int(pt["id"]), 0),
                    revision_count=rev_counts.get(int(pt["id"]), 0),
                )
                for pt in part_rows
            ]
            hydrated_para = self._hydrate_paragraph_row(paragraph, hydrated_parts, include_parts=False)

        return {
            "paper": {
                "id": paper["id"],
                "title": paper["title"],
                "thesis": paper["thesis"],
                "author": paper["author"],
            },
            "section": {
                "id": section["id"],
                "title": section["title"],
                "job": section["job"],
                "position": section["position"],
            },
            "paragraph": hydrated_para,
            "parts": hydrated_parts,
            "rollup": hydrated_para["job_rollup"],
            "current_rollup_hash": hydrated_para["current_rollup_hash"],
            "readings": para_readings,
        }

    def save_paragraph_rollup(
        self,
        paragraph_id: int,
        rollup_feedback: dict[str, Any] | None,
        rollup_hash: str,
    ) -> dict[str, Any]:
        """Atomically persist AI paragraph rollup feedback, guarding against stale concurrent overwrites."""
        now = utc_now_iso()
        fb_json = json.dumps(rollup_feedback) if rollup_feedback is not None else None
        clean_hash = str(rollup_hash or "")
        with self.write_tx() as conn:
            row = conn.execute("SELECT * FROM paragraphs WHERE id = ?", (paragraph_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Paragraph {paragraph_id} not found.")
            parts_summary = self._get_paragraph_parts_summary_conn(conn, paragraph_id)
            live_hash = compute_paragraph_rollup_hash(row["job"] or "", parts_summary)
            existing_hash = row["rollup_hash"] or ""
            # Never overwrite an already-fresh rollup with an older concurrent run's stale verdict.
            if (
                rollup_feedback is not None
                and row["rollup_feedback"] is not None
                and existing_hash == live_hash
                and clean_hash != live_hash
            ):
                return self._hydrate_paragraph_row(row, parts_summary, include_parts=False)

            checked_at = now if rollup_feedback is not None else None
            conn.execute(
                """
                UPDATE paragraphs
                SET rollup_feedback = ?,
                    rollup_hash = ?,
                    rollup_checked_at = ?
                WHERE id = ?
                """,
                (fb_json, clean_hash if rollup_feedback is not None else "", checked_at, paragraph_id),
            )
            updated = conn.execute("SELECT * FROM paragraphs WHERE id = ?", (paragraph_id,)).fetchone()
            return self._hydrate_paragraph_row(updated, parts_summary, include_parts=False)

    def verify_scope_belongs_to_paper(
        self,
        paper_id: int,
        scope_type: str,
        scope_id: int,
    ) -> None:
        """Read-only check verifying `paper_id` and `(scope_type, scope_id)` ownership."""
        valid_scope_id = _validate_optional_int(scope_id, "scope_id")
        if valid_scope_id is None:
            raise ValidationError("'scope_id' must be an integer.")
        with self.read_conn() as conn:
            self._verify_scope_belongs_to_paper_conn(conn, paper_id, scope_type, valid_scope_id)

    def _verify_scope_belongs_to_paper_conn(
        self,
        conn: sqlite3.Connection,
        paper_id: int,
        scope_type: str,
        scope_id: int,
    ) -> None:
        if scope_type not in VALID_SCOPES:
            raise ValidationError(
                f"Invalid scope_type '{scope_type}'. Expected paper, section, paragraph, or part."
            )
        paper_row = conn.execute("SELECT id FROM papers WHERE id = ?", (paper_id,)).fetchone()
        if paper_row is None:
            raise NotFoundError(f"Paper {paper_id} not found.")

        if scope_type == "paper":
            if scope_id != paper_id:
                raise ValidationError(
                    f"Paper-scoped reading scope_id ({scope_id}) must match paper_id ({paper_id})."
                )
            return
        if scope_type == "section":
            row = conn.execute("SELECT paper_id FROM sections WHERE id = ?", (scope_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Section {scope_id} not found.")
            if row["paper_id"] != paper_id:
                raise ValidationError(f"Section {scope_id} does not belong to paper {paper_id}.")
            return
        if scope_type == "paragraph":
            row = conn.execute(
                """
                SELECT s.paper_id
                FROM paragraphs p
                JOIN sections s ON s.id = p.section_id
                WHERE p.id = ?
                """,
                (scope_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"Paragraph {scope_id} not found.")
            if row["paper_id"] != paper_id:
                raise ValidationError(f"Paragraph {scope_id} does not belong to paper {paper_id}.")
            return
        if scope_type == "part":
            row = conn.execute(
                """
                SELECT s.paper_id
                FROM parts pt
                JOIN paragraphs p ON p.id = pt.paragraph_id
                JOIN sections s ON s.id = p.section_id
                WHERE pt.id = ?
                """,
                (scope_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"Part {scope_id} not found.")
            if row["paper_id"] != paper_id:
                raise ValidationError(f"Part {scope_id} does not belong to paper {paper_id}.")

    # ------------------------------------------------------------------
    # Papers
    # ------------------------------------------------------------------

    def count_papers(self) -> int:
        with self.read_conn() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM papers").fetchone()
            return int(row["cnt"]) if row else 0

    def list_papers(self) -> list[dict[str, Any]]:
        with self.read_conn() as conn:
            papers = conn.execute(
                "SELECT * FROM papers ORDER BY updated_at DESC, id DESC"
            ).fetchall()
            results: list[dict[str, Any]] = []
            for p in papers:
                pid = p["id"]
                sec_cnt = conn.execute(
                    "SELECT COUNT(*) AS c FROM sections WHERE paper_id = ?",
                    (pid,),
                ).fetchone()["c"]
                para_cnt = conn.execute(
                    """
                    SELECT COUNT(*) AS c
                    FROM paragraphs pr
                    JOIN sections s ON s.id = pr.section_id
                    WHERE s.paper_id = ?
                    """,
                    (pid,),
                ).fetchone()["c"]
                status_rows = conn.execute(
                    """
                    SELECT pt.accuracy_status, COUNT(*) AS c,
                           SUM(
                               CASE
                                   WHEN TRIM(
                                       REPLACE(REPLACE(REPLACE(pt.draft_text, char(10), ' '), char(13), ' '), char(9), ' ')
                                   ) != '' THEN 1
                                   ELSE 0
                               END
                           ) AS drafted
                    FROM parts pt
                    JOIN paragraphs pr ON pr.id = pt.paragraph_id
                    JOIN sections s ON s.id = pr.section_id
                    WHERE s.paper_id = ?
                    GROUP BY pt.accuracy_status
                    """,
                    (pid,),
                ).fetchall()
                counts = {"ungraded": 0, "green": 0, "yellow": 0, "red": 0}
                total_parts = 0
                drafted_parts = 0
                for sr in status_rows:
                    st = sr["accuracy_status"]
                    c = int(sr["c"] or 0)
                    counts[st] = c
                    total_parts += c
                    drafted_parts += int(sr["drafted"] or 0)
                results.append(
                    {
                        "id": pid,
                        "title": p["title"],
                        "thesis": p["thesis"],
                        "author": p["author"],
                        "template_id": p["template_id"] if "template_id" in p.keys() else "",
                        "section_count": int(sec_cnt),
                        "paragraph_count": int(para_cnt),
                        "part_count": total_parts,
                        "drafted_part_count": drafted_parts,
                        "accuracy_counts": counts,
                        "created_at": p["created_at"],
                        "updated_at": p["updated_at"],
                    }
                )
            return results

    def create_paper(
        self,
        title: str,
        thesis: str = "",
        author: str = "",
        init_structure: bool = True,
        template_id: str = "",
    ) -> dict[str, Any]:
        clean_title = (title or "").strip()
        if not clean_title:
            raise ValidationError("Paper title cannot be empty.")
        now = utc_now_iso()
        with self.write_tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO papers (title, thesis, author, template_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_title,
                    (thesis or "").strip(),
                    (author or "").strip(),
                    (template_id or "").strip(),
                    now,
                    now,
                ),
            )
            paper_id = int(cur.lastrowid)
            if init_structure:
                sec_cur = conn.execute(
                    """
                    INSERT INTO sections (paper_id, title, job, position, created_at, updated_at)
                    VALUES (?, ?, ?, 0, ?, ?)
                    """,
                    (paper_id, "1. Introduction", "Motivate the problem and state the paper's thesis.", now, now),
                )
                sec_id = int(sec_cur.lastrowid)
                para_cur = conn.execute(
                    """
                    INSERT INTO paragraphs (section_id, job, position, created_at, updated_at)
                    VALUES (?, ?, 0, ?, ?)
                    """,
                    (sec_id, "Introduce the target philosophical tension and preview the argument.", now, now),
                )
                para_id = int(para_cur.lastrowid)
                conn.execute(
                    """
                    INSERT INTO parts (
                        paragraph_id, job, example_text, draft_text, sentence_count, position, created_at, updated_at
                    ) VALUES (?, ?, '', '', 0, 0, ?, ?)
                    """,
                    (para_id, "State the focal puzzle or thesis under dispute in 1-3 sentences.", now, now),
                )
        return self.get_paper_tree(paper_id)

    def _insert_paper_tree_conn(
        self,
        conn: sqlite3.Connection,
        tree: dict[str, Any],
        now: str,
    ) -> int:
        title = str(tree.get("title") or "").strip()
        if not title:
            raise ValidationError("Paper title cannot be empty.")
        thesis = str(tree.get("thesis") or "").strip()
        author = str(tree.get("author") or "").strip()
        template_id = str(tree.get("template_id") or "").strip()
        sections_raw = tree.get("sections")
        valid_sections = (
            [sec for sec in sections_raw if isinstance(sec, dict)]
            if isinstance(sections_raw, list)
            else []
        )

        cur = conn.execute(
            """
            INSERT INTO papers (title, thesis, author, template_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (title, thesis, author, template_id, now, now),
        )
        paper_id = int(cur.lastrowid)

        for s_idx, sec in enumerate(valid_sections):
            sec_title = str(sec.get("title") or "").strip() or f"Section {s_idx + 1}"
            sec_job = str(sec.get("job") or "").strip()
            sec_cur = conn.execute(
                """
                INSERT INTO sections (paper_id, title, job, position, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (paper_id, sec_title, sec_job, s_idx, now, now),
            )
            sec_id = int(sec_cur.lastrowid)

            paragraphs_raw = sec.get("paragraphs")
            valid_paragraphs = (
                [p for p in paragraphs_raw if isinstance(p, dict)]
                if isinstance(paragraphs_raw, list)
                else []
            )
            for p_idx, para in enumerate(valid_paragraphs):
                para_job = str(para.get("job") or "").strip()
                para_cur = conn.execute(
                    """
                    INSERT INTO paragraphs (section_id, job, position, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (sec_id, para_job, p_idx, now, now),
                )
                para_id = int(para_cur.lastrowid)

                parts_raw = para.get("parts")
                valid_parts = (
                    [pt for pt in parts_raw if isinstance(pt, dict)]
                    if isinstance(parts_raw, list)
                    else []
                )
                for pt_idx, pt in enumerate(valid_parts):
                    pt_job = str(pt.get("job") or "").strip()
                    example_text = str(pt.get("example_text") or "").strip()
                    draft_text = str(pt.get("draft_text") or "").strip()
                    sent_cnt = count_academic_sentences(draft_text)
                    conn.execute(
                        """
                        INSERT INTO parts (
                            paragraph_id, job, example_text, draft_text,
                            sentence_count, position, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (para_id, pt_job, example_text, draft_text, sent_cnt, pt_idx, now, now),
                    )
        return paper_id

    def create_paper_from_tree(self, tree: dict[str, Any]) -> dict[str, Any]:
        """Atomically persist an entire structured paper tree (used by seed & outline import)."""
        now = utc_now_iso()
        with self.write_tx() as conn:
            paper_id = self._insert_paper_tree_conn(conn, tree, now)
        return self.get_paper_tree(paper_id)

    def seed_paper_if_empty(self, tree: dict[str, Any]) -> dict[str, Any] | None:
        """Atomically seed `tree` iff the `papers` table has zero rows inside one `BEGIN IMMEDIATE` tx."""
        now = utc_now_iso()
        paper_id: int | None = None
        with self.write_tx() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM papers").fetchone()
            if int(row["cnt"] if row else 0) == 0:
                paper_id = self._insert_paper_tree_conn(conn, tree, now)
        return self.get_paper_tree(paper_id) if paper_id is not None else None

    def apply_parsed_outline(
        self,
        paper_id: int,
        parsed_tree: dict[str, Any],
        *,
        strategy: str = "append",
    ) -> tuple[dict[str, Any], int]:
        """Atomically append or replace a paper's Sections/Paragraphs/Parts from a parsed outline tree.

        When `strategy == 'replace'`, deletes section/paragraph/part-scoped readings while
        preserving paper-scoped (`scope_type = 'paper'`) readings inside the same `BEGIN IMMEDIATE` tx.
        """
        norm_strategy = (strategy or "append").strip().lower()
        if norm_strategy not in ("append", "replace"):
            raise ValidationError(
                f"Invalid outline apply strategy '{strategy}'. Expected 'append' or 'replace'."
            )
        if not isinstance(parsed_tree, dict):
            raise ValidationError("Parsed outline must be a JSON object.")
        sections_in = parsed_tree.get("sections")
        if not isinstance(sections_in, list) or not sections_in:
            raise ValidationError("Parsed outline must contain at least one section.")
        valid_sections = [sec for sec in sections_in if isinstance(sec, dict)]
        if not valid_sections:
            raise ValidationError("Parsed outline must contain at least one valid section object.")

        now = utc_now_iso()
        deleted_scoped_readings = 0
        with self.write_tx() as conn:
            paper_row = conn.execute("SELECT * FROM papers WHERE id = ?", (paper_id,)).fetchone()
            if paper_row is None:
                raise NotFoundError(f"Paper {paper_id} not found.")

            if norm_strategy == "replace":
                cur_del = conn.execute(
                    """
                    DELETE FROM readings
                    WHERE paper_id = ? AND scope_type IN ('section', 'paragraph', 'part')
                    """,
                    (paper_id,),
                )
                deleted_scoped_readings = int(cur_del.rowcount or 0)
                conn.execute("DELETE FROM sections WHERE paper_id = ?", (paper_id,))
                base_sec_pos = 0
            else:
                pos_row = conn.execute(
                    "SELECT COALESCE(MAX(position) + 1, 0) AS next_pos FROM sections WHERE paper_id = ?",
                    (paper_id,),
                ).fetchone()
                base_sec_pos = int(pos_row["next_pos"] if pos_row else 0)

            for s_idx, sec in enumerate(valid_sections):
                sec_title = str(sec.get("title") or "").strip() or f"{base_sec_pos + s_idx + 1}. Section"
                sec_job = str(sec.get("job") or "").strip()
                sec_cur = conn.execute(
                    """
                    INSERT INTO sections (paper_id, title, job, position, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (paper_id, sec_title, sec_job, base_sec_pos + s_idx, now, now),
                )
                sec_id = int(sec_cur.lastrowid)

                paragraphs_in = sec.get("paragraphs")
                valid_paragraphs = (
                    [p for p in paragraphs_in if isinstance(p, dict)]
                    if isinstance(paragraphs_in, list)
                    else []
                )
                if not valid_paragraphs:
                    valid_paragraphs = [
                        {
                            "job": sec_job or f"Develop {sec_title}.",
                            "parts": [{"job": sec_job or f"Open {sec_title}.", "example_text": "", "draft_text": ""}],
                        }
                    ]

                for p_idx, para in enumerate(valid_paragraphs):
                    para_job = str(para.get("job") or "").strip()
                    para_cur = conn.execute(
                        """
                        INSERT INTO paragraphs (section_id, job, position, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (sec_id, para_job, p_idx, now, now),
                    )
                    para_id = int(para_cur.lastrowid)

                    parts_in = para.get("parts")
                    valid_parts = (
                        [pt for pt in parts_in if isinstance(pt, dict)]
                        if isinstance(parts_in, list)
                        else []
                    )
                    if not valid_parts:
                        valid_parts = [{"job": para_job or "Develop this paragraph's argument.", "example_text": "", "draft_text": ""}]

                    for pt_idx, pt in enumerate(valid_parts):
                        pt_job = str(pt.get("job") or "").strip()
                        example_text = str(pt.get("example_text") or "").strip()
                        draft_text = str(pt.get("draft_text") or "").strip()
                        sent_cnt = count_academic_sentences(draft_text)
                        conn.execute(
                            """
                            INSERT INTO parts (
                                paragraph_id, job, example_text, draft_text,
                                sentence_count, position, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (para_id, pt_job, example_text, draft_text, sent_cnt, pt_idx, now, now),
                        )

            # Populate missing paper thesis/author only if currently blank.
            parsed_thesis = str(parsed_tree.get("thesis") or "").strip()
            parsed_author = str(parsed_tree.get("author") or "").strip()
            next_thesis = paper_row["thesis"] if (paper_row["thesis"] or "").strip() else parsed_thesis
            next_author = paper_row["author"] if (paper_row["author"] or "").strip() else parsed_author
            conn.execute(
                "UPDATE papers SET thesis = ?, author = ?, updated_at = ? WHERE id = ?",
                (next_thesis, next_author, now, paper_id),
            )

        return self.get_paper_tree(paper_id), deleted_scoped_readings

    def get_paper_tree(self, paper_id: int) -> dict[str, Any]:
        with self.read_conn() as conn:
            paper = conn.execute("SELECT * FROM papers WHERE id = ?", (paper_id,)).fetchone()
            if paper is None:
                raise NotFoundError(f"Paper {paper_id} not found.")

            section_rows = conn.execute(
                "SELECT * FROM sections WHERE paper_id = ? ORDER BY position ASC, id ASC",
                (paper_id,),
            ).fetchall()
            paragraph_rows = conn.execute(
                """
                SELECT pr.*
                FROM paragraphs pr
                JOIN sections s ON s.id = pr.section_id
                WHERE s.paper_id = ?
                ORDER BY pr.position ASC, pr.id ASC
                """,
                (paper_id,),
            ).fetchall()
            part_rows = conn.execute(
                """
                SELECT pt.*
                FROM parts pt
                JOIN paragraphs pr ON pr.id = pt.paragraph_id
                JOIN sections s ON s.id = pr.section_id
                WHERE s.paper_id = ?
                ORDER BY pt.position ASC, pt.id ASC
                """,
                (paper_id,),
            ).fetchall()
            reading_rows = conn.execute(
                "SELECT * FROM readings WHERE paper_id = ? ORDER BY id ASC",
                (paper_id,),
            ).fetchall()
            eval_count_rows = conn.execute(
                """
                SELECT part_id, COUNT(*) AS cnt
                FROM evaluation_runs
                WHERE paper_id = ?
                GROUP BY part_id
                """,
                (paper_id,),
            ).fetchall()
            rev_count_rows = conn.execute(
                """
                SELECT part_id, COUNT(*) AS cnt
                FROM part_revisions
                WHERE paper_id = ?
                GROUP BY part_id
                """,
                (paper_id,),
            ).fetchall()

        eval_counts_by_part = {int(r["part_id"]): int(r["cnt"]) for r in eval_count_rows}
        rev_counts_by_part = {int(r["part_id"]): int(r["cnt"]) for r in rev_count_rows}
        readings = [self._hydrate_reading_row(r) for r in reading_rows]
        readings_by_scope: dict[tuple[str, int], list[dict[str, Any]]] = {}
        for r in readings:
            readings_by_scope.setdefault((r["scope_type"], r["scope_id"]), []).append(r)

        paras_by_section: dict[int, list[sqlite3.Row]] = {}
        for pr in paragraph_rows:
            paras_by_section.setdefault(pr["section_id"], []).append(pr)

        parts_by_para: dict[int, list[sqlite3.Row]] = {}
        for pt in part_rows:
            parts_by_para.setdefault(pt["paragraph_id"], []).append(pt)

        paper_readings = readings_by_scope.get(("paper", paper_id), [])
        sections_out: list[dict[str, Any]] = []
        accuracy_counts = {"ungraded": 0, "green": 0, "yellow": 0, "red": 0}
        total_parts = 0
        drafted_parts = 0
        over_budget_parts = 0

        for sec in section_rows:
            sec_id = sec["id"]
            sec_readings = readings_by_scope.get(("section", sec_id), [])
            paras_out: list[dict[str, Any]] = []

            for pr in paras_by_section.get(sec_id, []):
                para_id = pr["id"]
                para_readings = readings_by_scope.get(("paragraph", para_id), [])
                parts_out: list[dict[str, Any]] = []

                for pt in parts_by_para.get(para_id, []):
                    pt_id = pt["id"]
                    pt_readings = readings_by_scope.get(("part", pt_id), [])
                    cascaded = paper_readings + sec_readings + para_readings + pt_readings
                    hydrated_pt = self._hydrate_part_row(
                        pt,
                        cascaded,
                        evaluation_count=eval_counts_by_part.get(pt_id, 0),
                        revision_count=rev_counts_by_part.get(pt_id, 0),
                    )
                    parts_out.append(hydrated_pt)
                    accuracy_counts[hydrated_pt["accuracy_status"]] += 1
                    total_parts += 1
                    if hydrated_pt["draft_text"].strip():
                        drafted_parts += 1
                    if int(hydrated_pt.get("sentence_count") or 0) > 3:
                        over_budget_parts += 1

                paras_out.append(self._hydrate_paragraph_row(pr, parts_out, include_parts=True))

            sections_out.append(
                {
                    "id": sec_id,
                    "paper_id": paper_id,
                    "title": sec["title"],
                    "job": sec["job"],
                    "position": sec["position"],
                    "created_at": sec["created_at"],
                    "updated_at": sec["updated_at"],
                    "paragraphs": paras_out,
                }
            )

        return {
            "id": paper["id"],
            "title": paper["title"],
            "thesis": paper["thesis"],
            "author": paper["author"],
            "template_id": paper["template_id"] if "template_id" in paper.keys() else "",
            "created_at": paper["created_at"],
            "updated_at": paper["updated_at"],
            "part_count": total_parts,
            "drafted_part_count": drafted_parts,
            "over_budget_part_count": over_budget_parts,
            "accuracy_counts": accuracy_counts,
            "sections": sections_out,
            "readings": readings,
        }

    def update_paper(
        self,
        paper_id: int,
        *,
        title: str | None = None,
        thesis: str | None = None,
        author: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self.write_tx() as conn:
            row = conn.execute("SELECT * FROM papers WHERE id = ?", (paper_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Paper {paper_id} not found.")
            next_title = row["title"] if title is None else title.strip()
            if not next_title:
                raise ValidationError("Paper title cannot be empty.")
            next_thesis = row["thesis"] if thesis is None else thesis.strip()
            next_author = row["author"] if author is None else author.strip()
            conn.execute(
                """
                UPDATE papers
                SET title = ?, thesis = ?, author = ?, updated_at = ?
                WHERE id = ?
                """,
                (next_title, next_thesis, next_author, now, paper_id),
            )
        return self.get_paper_tree(paper_id)

    def delete_paper(self, paper_id: int) -> None:
        with self.write_tx() as conn:
            cur = conn.execute("DELETE FROM papers WHERE id = ?", (paper_id,))
            if cur.rowcount == 0:
                raise NotFoundError(f"Paper {paper_id} not found.")

    def duplicate_paper(
        self,
        paper_id: int,
        *,
        title: str | None = None,
    ) -> dict[str, Any]:
        """Atomically clone a paper, its outline/drafts/rollups, scoped readings, evaluations, and revisions."""
        if title is not None and not isinstance(title, str):
            raise ValidationError("'title' must be a string.")
        now = utc_now_iso()
        with self.write_tx() as conn:
            source_paper = conn.execute(
                "SELECT * FROM papers WHERE id = ?",
                (paper_id,),
            ).fetchone()
            if source_paper is None:
                raise NotFoundError(f"Paper {paper_id} not found.")

            if title is None:
                next_title = f"{source_paper['title']} (Copy)"
            else:
                next_title = title.strip()
                if not next_title:
                    raise ValidationError("Paper title cannot be empty.")

            template_id = (
                source_paper["template_id"] if "template_id" in source_paper.keys() else ""
            )
            cur = conn.execute(
                """
                INSERT INTO papers (title, thesis, author, template_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    next_title,
                    source_paper["thesis"],
                    source_paper["author"],
                    template_id,
                    now,
                    now,
                ),
            )
            new_paper_id = int(cur.lastrowid)

            section_rows = conn.execute(
                "SELECT * FROM sections WHERE paper_id = ? ORDER BY position ASC, id ASC",
                (paper_id,),
            ).fetchall()
            section_id_map: dict[int, int] = {}
            for s_idx, sec in enumerate(section_rows):
                sec_cur = conn.execute(
                    """
                    INSERT INTO sections (paper_id, title, job, position, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (new_paper_id, sec["title"], sec["job"], s_idx, now, now),
                )
                section_id_map[int(sec["id"])] = int(sec_cur.lastrowid)

            paragraph_rows = conn.execute(
                """
                SELECT pr.*
                FROM paragraphs pr
                JOIN sections s ON s.id = pr.section_id
                WHERE s.paper_id = ?
                ORDER BY s.position ASC, s.id ASC, pr.position ASC, pr.id ASC
                """,
                (paper_id,),
            ).fetchall()
            paragraph_id_map: dict[int, int] = {}
            para_pos_by_section: dict[int, int] = {}
            for pr in paragraph_rows:
                new_sec_id = section_id_map[int(pr["section_id"])]
                p_idx = para_pos_by_section.get(new_sec_id, 0)
                para_pos_by_section[new_sec_id] = p_idx + 1
                pr_keys = pr.keys()
                rollup_feedback = pr["rollup_feedback"] if "rollup_feedback" in pr_keys else None
                rollup_hash = pr["rollup_hash"] if "rollup_hash" in pr_keys else ""
                rollup_checked_at = pr["rollup_checked_at"] if "rollup_checked_at" in pr_keys else None
                pr_cur = conn.execute(
                    """
                    INSERT INTO paragraphs (
                        section_id, job, position,
                        rollup_feedback, rollup_hash, rollup_checked_at,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_sec_id,
                        pr["job"],
                        p_idx,
                        rollup_feedback,
                        rollup_hash,
                        rollup_checked_at,
                        now,
                        now,
                    ),
                )
                paragraph_id_map[int(pr["id"])] = int(pr_cur.lastrowid)

            part_rows = conn.execute(
                """
                SELECT pt.*
                FROM parts pt
                JOIN paragraphs pr ON pr.id = pt.paragraph_id
                JOIN sections s ON s.id = pr.section_id
                WHERE s.paper_id = ?
                ORDER BY s.position ASC, s.id ASC, pr.position ASC, pr.id ASC, pt.position ASC, pt.id ASC
                """,
                (paper_id,),
            ).fetchall()
            part_id_map: dict[int, int] = {}
            part_pos_by_para: dict[int, int] = {}
            for pt in part_rows:
                new_para_id = paragraph_id_map[int(pt["paragraph_id"])]
                pt_idx = part_pos_by_para.get(new_para_id, 0)
                part_pos_by_para[new_para_id] = pt_idx + 1
                pt_keys = pt.keys()
                raw_verified = pt["quote_verified_at"] if "quote_verified_at" in pt_keys else None
                raw_checked = pt["quote_checked_at"] if "quote_checked_at" in pt_keys else None
                q_verified = raw_verified if raw_verified is not None else raw_checked
                q_checked = raw_checked if raw_checked is not None else raw_verified
                pt_cur = conn.execute(
                    """
                    INSERT INTO parts (
                        paragraph_id, job, example_text, draft_text,
                        sentence_count, position,
                        accuracy_status, accuracy_summary, accuracy_rationale, accuracy_citations,
                        quote_verifications, quote_verified_at, quote_checked_at,
                        accuracy_checked_at, last_graded_hash,
                        coach_feedback, coach_seq, coach_checked_at,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (
                        new_para_id,
                        pt["job"],
                        pt["example_text"],
                        pt["draft_text"],
                        pt["sentence_count"],
                        pt_idx,
                        pt["accuracy_status"],
                        pt["accuracy_summary"],
                        pt["accuracy_rationale"],
                        pt["accuracy_citations"],
                        pt["quote_verifications"],
                        q_verified,
                        q_checked,
                        pt["accuracy_checked_at"],
                        pt["last_graded_hash"],
                        pt["coach_feedback"],
                        pt["coach_checked_at"],
                        now,
                        now,
                    ),
                )
                part_id_map[int(pt["id"])] = int(pt_cur.lastrowid)

            reading_rows = conn.execute(
                "SELECT * FROM readings WHERE paper_id = ? ORDER BY id ASC",
                (paper_id,),
            ).fetchall()
            for r in reading_rows:
                scope_type = r["scope_type"]
                old_scope_id = int(r["scope_id"])
                if scope_type == "paper":
                    new_scope_id = new_paper_id if old_scope_id == paper_id else None
                elif scope_type == "section":
                    new_scope_id = section_id_map.get(old_scope_id)
                elif scope_type == "paragraph":
                    new_scope_id = paragraph_id_map.get(old_scope_id)
                elif scope_type == "part":
                    new_scope_id = part_id_map.get(old_scope_id)
                else:
                    new_scope_id = None
                if new_scope_id is None:
                    # Skip dangling orphaned readings whose scope target no longer exists.
                    continue
                conn.execute(
                    """
                    INSERT INTO readings (
                        paper_id, scope_type, scope_id, doc_id, doc_title,
                        kind, locator, query_params, content_text, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_paper_id,
                        scope_type,
                        new_scope_id,
                        r["doc_id"],
                        r["doc_title"],
                        r["kind"],
                        r["locator"],
                        r["query_params"],
                        r["content_text"],
                        r["fetched_at"],
                    ),
                )

            eval_rows = conn.execute(
                "SELECT * FROM evaluation_runs WHERE paper_id = ? ORDER BY id ASC",
                (paper_id,),
            ).fetchall()
            for ev in eval_rows:
                new_part_id = part_id_map.get(int(ev["part_id"]))
                if new_part_id is None:
                    continue
                conn.execute(
                    """
                    INSERT INTO evaluation_runs (
                        paper_id, part_id, graded_hash, draft_snapshot, job_snapshot,
                        provider, model, status, summary, rationale,
                        citations_json, quote_verifications_json, trigger_source, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_paper_id,
                        new_part_id,
                        ev["graded_hash"],
                        ev["draft_snapshot"],
                        ev["job_snapshot"],
                        ev["provider"],
                        ev["model"],
                        ev["status"],
                        ev["summary"],
                        ev["rationale"],
                        ev["citations_json"],
                        ev["quote_verifications_json"],
                        ev["trigger_source"],
                        ev["created_at"],
                    ),
                )

            rev_rows = conn.execute(
                "SELECT * FROM part_revisions WHERE paper_id = ? ORDER BY id ASC",
                (paper_id,),
            ).fetchall()
            for rev in rev_rows:
                new_part_id = part_id_map.get(int(rev["part_id"]))
                if new_part_id is None:
                    continue
                conn.execute(
                    """
                    INSERT INTO part_revisions (
                        paper_id, part_id, draft_text, job_snapshot,
                        sentence_count, reason, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_paper_id,
                        new_part_id,
                        rev["draft_text"],
                        rev["job_snapshot"],
                        rev["sentence_count"],
                        rev["reason"],
                        rev["created_at"],
                    ),
                )

        cloned_tree = self.get_paper_tree(new_paper_id)
        cloned_tree["source_paper_id"] = paper_id
        return cloned_tree

    # ------------------------------------------------------------------
    # Sections
    # ------------------------------------------------------------------

    def create_section(
        self,
        paper_id: int,
        title: str,
        job: str = "",
        position: int | None = None,
        init_children: bool = True,
    ) -> dict[str, Any]:
        position = _validate_optional_int(position, "position")
        clean_title = (title or "").strip()
        if not clean_title:
            raise ValidationError("Section title cannot be empty.")
        now = utc_now_iso()
        with self.write_tx() as conn:
            paper = conn.execute("SELECT id FROM papers WHERE id = ?", (paper_id,)).fetchone()
            if paper is None:
                raise NotFoundError(f"Paper {paper_id} not found.")

            siblings = [
                int(r["id"])
                for r in conn.execute(
                    "SELECT id FROM sections WHERE paper_id = ? ORDER BY position ASC, id ASC",
                    (paper_id,),
                ).fetchall()
            ]
            target_pos = len(siblings) if position is None else max(0, min(int(position), len(siblings)))
            cur = conn.execute(
                """
                INSERT INTO sections (paper_id, title, job, position, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (paper_id, clean_title, (job or "").strip(), target_pos, now, now),
            )
            section_id = int(cur.lastrowid)
            siblings.insert(target_pos, section_id)
            self._renumber_siblings(conn, "sections", "paper_id", paper_id, siblings)

            if init_children:
                para_cur = conn.execute(
                    """
                    INSERT INTO paragraphs (section_id, job, position, created_at, updated_at)
                    VALUES (?, '', 0, ?, ?)
                    """,
                    (section_id, now, now),
                )
                para_id = int(para_cur.lastrowid)
                conn.execute(
                    """
                    INSERT INTO parts (
                        paragraph_id, job, example_text, draft_text, sentence_count, position, created_at, updated_at
                    ) VALUES (?, '', '', '', 0, 0, ?, ?)
                    """,
                    (para_id, now, now),
                )
            self._touch_paper(conn, paper_id, now)
            sec_row = conn.execute("SELECT * FROM sections WHERE id = ?", (section_id,)).fetchone()
        return {
            "id": sec_row["id"],
            "paper_id": sec_row["paper_id"],
            "title": sec_row["title"],
            "job": sec_row["job"],
            "position": sec_row["position"],
            "created_at": sec_row["created_at"],
            "updated_at": sec_row["updated_at"],
        }

    def update_section(
        self,
        section_id: int,
        *,
        title: str | None = None,
        job: str | None = None,
        position: int | None = None,
    ) -> dict[str, Any]:
        position = _validate_optional_int(position, "position")
        now = utc_now_iso()
        with self.write_tx() as conn:
            row = conn.execute("SELECT * FROM sections WHERE id = ?", (section_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Section {section_id} not found.")
            next_title = row["title"] if title is None else title.strip()
            if not next_title:
                raise ValidationError("Section title cannot be empty.")
            next_job = row["job"] if job is None else job.strip()
            conn.execute(
                "UPDATE sections SET title = ?, job = ?, updated_at = ? WHERE id = ?",
                (next_title, next_job, now, section_id),
            )
            if position is not None:
                self._move_sibling_conn(
                    conn,
                    table="sections",
                    parent_col="paper_id",
                    parent_id=row["paper_id"],
                    row_id=section_id,
                    position=position,
                    direction=None,
                )
            self._touch_paper(conn, row["paper_id"], now)
            updated = conn.execute("SELECT * FROM sections WHERE id = ?", (section_id,)).fetchone()
        return {
            "id": updated["id"],
            "paper_id": updated["paper_id"],
            "title": updated["title"],
            "job": updated["job"],
            "position": updated["position"],
            "created_at": updated["created_at"],
            "updated_at": updated["updated_at"],
        }

    def move_section(
        self,
        section_id: int,
        *,
        position: int | None = None,
        direction: str | None = None,
    ) -> dict[str, Any]:
        position = _validate_optional_int(position, "position")
        now = utc_now_iso()
        with self.write_tx() as conn:
            row = conn.execute("SELECT * FROM sections WHERE id = ?", (section_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Section {section_id} not found.")
            self._move_sibling_conn(
                conn,
                table="sections",
                parent_col="paper_id",
                parent_id=row["paper_id"],
                row_id=section_id,
                position=position,
                direction=direction,
            )
            conn.execute("UPDATE sections SET updated_at = ? WHERE id = ?", (now, section_id))
            self._touch_paper(conn, row["paper_id"], now)
            updated = conn.execute("SELECT * FROM sections WHERE id = ?", (section_id,)).fetchone()
        return {
            "id": updated["id"],
            "paper_id": updated["paper_id"],
            "title": updated["title"],
            "job": updated["job"],
            "position": updated["position"],
            "created_at": updated["created_at"],
            "updated_at": updated["updated_at"],
        }

    def delete_section(self, section_id: int) -> None:
        now = utc_now_iso()
        with self.write_tx() as conn:
            row = conn.execute("SELECT * FROM sections WHERE id = ?", (section_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Section {section_id} not found.")
            paper_id = int(row["paper_id"])

            para_ids = [
                int(r["id"])
                for r in conn.execute(
                    "SELECT id FROM paragraphs WHERE section_id = ?",
                    (section_id,),
                ).fetchall()
            ]
            part_ids: list[int] = []
            if para_ids:
                placeholders = ",".join("?" for _ in para_ids)
                part_ids = [
                    int(r["id"])
                    for r in conn.execute(
                        f"SELECT id FROM parts WHERE paragraph_id IN ({placeholders})",
                        para_ids,
                    ).fetchall()
                ]

            conn.execute(
                "DELETE FROM readings WHERE paper_id = ? AND scope_type = 'section' AND scope_id = ?",
                (paper_id, section_id),
            )
            if para_ids:
                ph = ",".join("?" for _ in para_ids)
                conn.execute(
                    f"DELETE FROM readings WHERE paper_id = ? AND scope_type = 'paragraph' AND scope_id IN ({ph})",
                    [paper_id, *para_ids],
                )
            if part_ids:
                ph = ",".join("?" for _ in part_ids)
                conn.execute(
                    f"DELETE FROM readings WHERE paper_id = ? AND scope_type = 'part' AND scope_id IN ({ph})",
                    [paper_id, *part_ids],
                )

            conn.execute("DELETE FROM sections WHERE id = ?", (section_id,))
            remaining = [
                int(r["id"])
                for r in conn.execute(
                    "SELECT id FROM sections WHERE paper_id = ? ORDER BY position ASC, id ASC",
                    (paper_id,),
                ).fetchall()
            ]
            self._renumber_siblings(conn, "sections", "paper_id", paper_id, remaining)
            self._touch_paper(conn, paper_id, now)

    # ------------------------------------------------------------------
    # Paragraphs
    # ------------------------------------------------------------------

    def create_paragraph(
        self,
        section_id: int,
        job: str = "",
        position: int | None = None,
        init_children: bool = True,
    ) -> dict[str, Any]:
        position = _validate_optional_int(position, "position")
        now = utc_now_iso()
        with self.write_tx() as conn:
            section = conn.execute(
                "SELECT id, paper_id FROM sections WHERE id = ?",
                (section_id,),
            ).fetchone()
            if section is None:
                raise NotFoundError(f"Section {section_id} not found.")
            paper_id = int(section["paper_id"])

            siblings = [
                int(r["id"])
                for r in conn.execute(
                    "SELECT id FROM paragraphs WHERE section_id = ? ORDER BY position ASC, id ASC",
                    (section_id,),
                ).fetchall()
            ]
            target_pos = len(siblings) if position is None else max(0, min(int(position), len(siblings)))
            cur = conn.execute(
                """
                INSERT INTO paragraphs (section_id, job, position, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (section_id, (job or "").strip(), target_pos, now, now),
            )
            paragraph_id = int(cur.lastrowid)
            siblings.insert(target_pos, paragraph_id)
            self._renumber_siblings(conn, "paragraphs", "section_id", section_id, siblings)

            if init_children:
                conn.execute(
                    """
                    INSERT INTO parts (
                        paragraph_id, job, example_text, draft_text, sentence_count, position, created_at, updated_at
                    ) VALUES (?, '', '', '', 0, 0, ?, ?)
                    """,
                    (paragraph_id, now, now),
                )
            self._touch_paper(conn, paper_id, now)
            para_row = conn.execute("SELECT * FROM paragraphs WHERE id = ?", (paragraph_id,)).fetchone()
            parts_summary = self._get_paragraph_parts_summary_conn(conn, paragraph_id)
        return self._hydrate_paragraph_row(para_row, parts_summary, include_parts=False)

    def update_paragraph(
        self,
        paragraph_id: int,
        *,
        job: str | None = None,
        position: int | None = None,
    ) -> dict[str, Any]:
        position = _validate_optional_int(position, "position")
        now = utc_now_iso()
        with self.write_tx() as conn:
            row = conn.execute("SELECT * FROM paragraphs WHERE id = ?", (paragraph_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Paragraph {paragraph_id} not found.")
            sec = conn.execute(
                "SELECT paper_id FROM sections WHERE id = ?",
                (row["section_id"],),
            ).fetchone()
            paper_id = int(sec["paper_id"])
            next_job = row["job"] if job is None else job.strip()
            conn.execute(
                "UPDATE paragraphs SET job = ?, updated_at = ? WHERE id = ?",
                (next_job, now, paragraph_id),
            )
            if position is not None:
                self._move_sibling_conn(
                    conn,
                    table="paragraphs",
                    parent_col="section_id",
                    parent_id=row["section_id"],
                    row_id=paragraph_id,
                    position=position,
                    direction=None,
                )
            self._touch_paper(conn, paper_id, now)
            updated = conn.execute("SELECT * FROM paragraphs WHERE id = ?", (paragraph_id,)).fetchone()
            parts_summary = self._get_paragraph_parts_summary_conn(conn, paragraph_id)
        return self._hydrate_paragraph_row(updated, parts_summary, include_parts=False)

    def move_paragraph(
        self,
        paragraph_id: int,
        *,
        position: int | None = None,
        direction: str | None = None,
    ) -> dict[str, Any]:
        position = _validate_optional_int(position, "position")
        now = utc_now_iso()
        with self.write_tx() as conn:
            row = conn.execute("SELECT * FROM paragraphs WHERE id = ?", (paragraph_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Paragraph {paragraph_id} not found.")
            sec = conn.execute(
                "SELECT paper_id FROM sections WHERE id = ?",
                (row["section_id"],),
            ).fetchone()
            self._move_sibling_conn(
                conn,
                table="paragraphs",
                parent_col="section_id",
                parent_id=row["section_id"],
                row_id=paragraph_id,
                position=position,
                direction=direction,
            )
            conn.execute("UPDATE paragraphs SET updated_at = ? WHERE id = ?", (now, paragraph_id))
            self._touch_paper(conn, int(sec["paper_id"]), now)
            updated = conn.execute("SELECT * FROM paragraphs WHERE id = ?", (paragraph_id,)).fetchone()
            parts_summary = self._get_paragraph_parts_summary_conn(conn, paragraph_id)
        return self._hydrate_paragraph_row(updated, parts_summary, include_parts=False)

    def delete_paragraph(self, paragraph_id: int) -> None:
        now = utc_now_iso()
        with self.write_tx() as conn:
            row = conn.execute("SELECT * FROM paragraphs WHERE id = ?", (paragraph_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Paragraph {paragraph_id} not found.")
            section_id = int(row["section_id"])
            sec = conn.execute("SELECT paper_id FROM sections WHERE id = ?", (section_id,)).fetchone()
            paper_id = int(sec["paper_id"])

            part_ids = [
                int(r["id"])
                for r in conn.execute(
                    "SELECT id FROM parts WHERE paragraph_id = ?",
                    (paragraph_id,),
                ).fetchall()
            ]
            conn.execute(
                "DELETE FROM readings WHERE paper_id = ? AND scope_type = 'paragraph' AND scope_id = ?",
                (paper_id, paragraph_id),
            )
            if part_ids:
                ph = ",".join("?" for _ in part_ids)
                conn.execute(
                    f"DELETE FROM readings WHERE paper_id = ? AND scope_type = 'part' AND scope_id IN ({ph})",
                    [paper_id, *part_ids],
                )

            conn.execute("DELETE FROM paragraphs WHERE id = ?", (paragraph_id,))
            remaining = [
                int(r["id"])
                for r in conn.execute(
                    "SELECT id FROM paragraphs WHERE section_id = ? ORDER BY position ASC, id ASC",
                    (section_id,),
                ).fetchall()
            ]
            self._renumber_siblings(conn, "paragraphs", "section_id", section_id, remaining)
            self._touch_paper(conn, paper_id, now)

    # ------------------------------------------------------------------
    # Parts
    # ------------------------------------------------------------------

    def get_part(self, part_id: int) -> dict[str, Any]:
        with self.read_conn() as conn:
            return self._hydrate_part_conn(conn, part_id)

    def _get_part_context_conn(self, conn: sqlite3.Connection, part_id: int) -> dict[str, Any]:
        paper, section, paragraph, part = self._get_part_ancestry_conn(conn, part_id)
        sibling_rows = conn.execute(
            "SELECT * FROM parts WHERE paragraph_id = ? ORDER BY position ASC, id ASC",
            (paragraph["id"],),
        ).fetchall()
        cascaded_readings = self._get_cascaded_readings_conn(
            conn,
            paper["id"],
            section["id"],
            paragraph["id"],
            part["id"],
        )
        cnt_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM evaluation_runs WHERE part_id = ?",
            (part["id"],),
        ).fetchone()
        eval_cnt = int(cnt_row["cnt"]) if cnt_row else 0
        rev_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM part_revisions WHERE part_id = ?",
            (part["id"],),
        ).fetchone()
        rev_cnt = int(rev_row["cnt"]) if rev_row else 0
        hydrated_part = self._hydrate_part_row(
            part,
            cascaded_readings,
            evaluation_count=eval_cnt,
            revision_count=rev_cnt,
        )
        hydrated_para = self._hydrate_paragraph_row(
            paragraph,
            self._get_paragraph_parts_summary_conn(conn, paragraph["id"]),
            include_parts=False,
        )
        siblings = [
            {
                "id": s["id"],
                "position": s["position"],
                "job": s["job"] or "",
                "example_text": s["example_text"] or "",
                "draft_text": s["draft_text"] or "",
                "is_target": s["id"] == part["id"],
            }
            for s in sibling_rows
        ]
        sec_para_rows = conn.execute(
            "SELECT * FROM paragraphs WHERE section_id = ? ORDER BY position ASC, id ASC",
            (section["id"],),
        ).fetchall()
        sec_para_ids = [int(p["id"]) for p in sec_para_rows]
        sec_parts_by_para: dict[int, list[dict[str, Any]]] = {}
        if sec_para_ids:
            ph = ",".join("?" for _ in sec_para_ids)
            for pt_r in conn.execute(
                f"SELECT id, paragraph_id, position, job, example_text, draft_text FROM parts "
                f"WHERE paragraph_id IN ({ph}) ORDER BY position ASC, id ASC",
                sec_para_ids,
            ).fetchall():
                sec_parts_by_para.setdefault(int(pt_r["paragraph_id"]), []).append(
                    {
                        "id": int(pt_r["id"]),
                        "position": int(pt_r["position"]),
                        "job": pt_r["job"] or "",
                        "example_text": pt_r["example_text"] or "",
                        "draft_text": pt_r["draft_text"] or "",
                        "is_target": int(pt_r["id"]) == int(part["id"]),
                    }
                )
        section_paragraphs = [
            {
                "id": int(pr["id"]),
                "position": int(pr["position"]),
                "job": pr["job"] or "",
                "is_target": int(pr["id"]) == int(paragraph["id"]),
                "parts": sec_parts_by_para.get(int(pr["id"]), []),
            }
            for pr in sec_para_rows
        ]
        return {
            "paper": {
                "id": paper["id"],
                "title": paper["title"],
                "thesis": paper["thesis"],
                "author": paper["author"],
            },
            "section": {
                "id": section["id"],
                "title": section["title"],
                "job": section["job"],
                "position": section["position"],
            },
            "paragraph": hydrated_para,
            "part": hydrated_part,
            "sibling_parts": siblings,
            "section_paragraphs": section_paragraphs,
            "readings": cascaded_readings,
        }

    def get_part_context(self, part_id: int) -> dict[str, Any]:
        """Return full hierarchical context, sibling parts, section context, and cascaded readings."""
        with self.read_conn() as conn:
            return self._get_part_context_conn(conn, part_id)

    def list_part_ids_for_section(self, section_id: int) -> list[int]:
        with self.read_conn() as conn:
            sec = conn.execute("SELECT id FROM sections WHERE id = ?", (section_id,)).fetchone()
            if sec is None:
                raise NotFoundError(f"Section {section_id} not found.")
            rows = conn.execute(
                """
                SELECT pt.id
                FROM parts pt
                JOIN paragraphs pr ON pr.id = pt.paragraph_id
                WHERE pr.section_id = ?
                ORDER BY pr.position ASC, pt.position ASC, pt.id ASC
                """,
                (section_id,),
            ).fetchall()
            return [int(r["id"]) for r in rows]

    def list_part_ids_for_paper(self, paper_id: int) -> list[int]:
        with self.read_conn() as conn:
            paper = conn.execute("SELECT id FROM papers WHERE id = ?", (paper_id,)).fetchone()
            if paper is None:
                raise NotFoundError(f"Paper {paper_id} not found.")
            rows = conn.execute(
                """
                SELECT pt.id
                FROM parts pt
                JOIN paragraphs pr ON pr.id = pt.paragraph_id
                JOIN sections s ON s.id = pr.section_id
                WHERE s.paper_id = ?
                ORDER BY s.position ASC, pr.position ASC, pt.position ASC, pt.id ASC
                """,
                (paper_id,),
            ).fetchall()
            return [int(r["id"]) for r in rows]

    def create_part(
        self,
        paragraph_id: int,
        job: str = "",
        example_text: str = "",
        draft_text: str = "",
        position: int | None = None,
    ) -> dict[str, Any]:
        position = _validate_optional_int(position, "position")
        now = utc_now_iso()
        raw_draft = draft_text or ""
        clean_draft = raw_draft if raw_draft.strip() else ""
        sent_cnt = count_academic_sentences(clean_draft)
        with self.write_tx() as conn:
            para = conn.execute(
                """
                SELECT pr.id, s.paper_id
                FROM paragraphs pr
                JOIN sections s ON s.id = pr.section_id
                WHERE pr.id = ?
                """,
                (paragraph_id,),
            ).fetchone()
            if para is None:
                raise NotFoundError(f"Paragraph {paragraph_id} not found.")
            paper_id = int(para["paper_id"])

            siblings = [
                int(r["id"])
                for r in conn.execute(
                    "SELECT id FROM parts WHERE paragraph_id = ? ORDER BY position ASC, id ASC",
                    (paragraph_id,),
                ).fetchall()
            ]
            target_pos = len(siblings) if position is None else max(0, min(int(position), len(siblings)))
            cur = conn.execute(
                """
                INSERT INTO parts (
                    paragraph_id, job, example_text, draft_text,
                    sentence_count, position, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    paragraph_id,
                    (job or "").strip(),
                    (example_text or "").strip(),
                    clean_draft,
                    sent_cnt,
                    target_pos,
                    now,
                    now,
                ),
            )
            part_id = int(cur.lastrowid)
            siblings.insert(target_pos, part_id)
            self._renumber_siblings(conn, "parts", "paragraph_id", paragraph_id, siblings)
            self._touch_paper(conn, paper_id, now)
            return self._hydrate_part_conn(conn, part_id)

    @staticmethod
    def _hydrate_revision_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "paper_id": int(row["paper_id"]),
            "part_id": int(row["part_id"]),
            "draft_text": row["draft_text"] or "",
            "job_snapshot": row["job_snapshot"] or "",
            "sentence_count": int(row["sentence_count"] or 0),
            "reason": row["reason"] or "manual",
            "created_at": row["created_at"],
        }

    @classmethod
    def _insert_part_revision_conn(
        cls,
        conn: sqlite3.Connection,
        *,
        paper_id: int,
        part_id: int,
        draft_text: str,
        job_snapshot: str,
        reason: str,
        now: str,
        dedup_if_same_reason_and_text: bool = False,
    ) -> dict[str, Any] | None:
        raw_draft = draft_text or ""
        if not raw_draft.strip():
            return None
        clean_reason = (reason or "manual").strip()[:64] or "manual"
        clean_job = (job_snapshot or "").strip()
        if dedup_if_same_reason_and_text:
            latest = conn.execute(
                "SELECT * FROM part_revisions WHERE part_id = ? ORDER BY id DESC LIMIT 1",
                (part_id,),
            ).fetchone()
            if (
                latest is not None
                and (latest["draft_text"] or "") == raw_draft
                and (latest["reason"] or "") == clean_reason
            ):
                return cls._hydrate_revision_row(latest)
        sent_cnt = count_academic_sentences(raw_draft)
        cur = conn.execute(
            """
            INSERT INTO part_revisions (
                paper_id, part_id, draft_text, job_snapshot, sentence_count, reason, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (paper_id, part_id, raw_draft, clean_job, sent_cnt, clean_reason, now),
        )
        rev_id = int(cur.lastrowid)
        row = conn.execute("SELECT * FROM part_revisions WHERE id = ?", (rev_id,)).fetchone()
        return cls._hydrate_revision_row(row) if row is not None else None

    def create_part_revision(
        self,
        part_id: int,
        *,
        reason: str = "manual",
        draft_text: str | None = None,
        job_snapshot: str | None = None,
        dedup_if_same_reason_and_text: bool = False,
    ) -> dict[str, Any] | None:
        """Create a non-destructive revision snapshot of a Part's draft_text."""
        now = utc_now_iso()
        with self.write_tx() as conn:
            paper, _, _, part = self._get_part_ancestry_conn(conn, part_id)
            snap_draft = part["draft_text"] if draft_text is None else draft_text
            snap_job = part["job"] if job_snapshot is None else job_snapshot
            return self._insert_part_revision_conn(
                conn,
                paper_id=int(paper["id"]),
                part_id=part_id,
                draft_text=snap_draft or "",
                job_snapshot=snap_job or "",
                reason=reason,
                now=now,
                dedup_if_same_reason_and_text=dedup_if_same_reason_and_text,
            )

    def list_part_revisions(self, part_id: int) -> list[dict[str, Any]]:
        """List revision snapshots for a Part in reverse chronological order (newest first)."""
        with self.read_conn() as conn:
            part = conn.execute("SELECT id FROM parts WHERE id = ?", (part_id,)).fetchone()
            if part is None:
                raise NotFoundError(f"Part {part_id} not found.")
            rows = conn.execute(
                "SELECT * FROM part_revisions WHERE part_id = ? ORDER BY id DESC",
                (part_id,),
            ).fetchall()
        return [self._hydrate_revision_row(r) for r in rows]

    def restore_part_revision(
        self,
        part_id: int,
        revision_id: int,
        *,
        restore_job: bool = False,
    ) -> dict[str, Any]:
        """Non-destructively restore a Part's draft from a revision snapshot (auto-backing up current draft)."""
        now = utc_now_iso()
        with self.write_tx() as conn:
            paper, _, paragraph, part = self._get_part_ancestry_conn(conn, part_id)
            paper_id = int(paper["id"])
            para_id = int(paragraph["id"])
            rev_row = conn.execute(
                "SELECT * FROM part_revisions WHERE id = ? AND part_id = ?",
                (revision_id, part_id),
            ).fetchone()
            if rev_row is None:
                raise NotFoundError(f"Revision {revision_id} not found for Part {part_id}.")

            restored_rev = self._hydrate_revision_row(rev_row)
            target_draft = restored_rev["draft_text"]
            live_draft = part["draft_text"] or ""

            backup_rev: dict[str, Any] | None = None
            if live_draft.strip() and live_draft != target_draft:
                backup_rev = self._insert_part_revision_conn(
                    conn,
                    paper_id=paper_id,
                    part_id=part_id,
                    draft_text=live_draft,
                    job_snapshot=part["job"] or "",
                    reason="pre_restore",
                    now=now,
                )

            next_job = (
                restored_rev["job_snapshot"].strip()
                if (restore_job and restored_rev["job_snapshot"].strip())
                else (part["job"] or "")
            )
            if not target_draft.strip():
                conn.execute(
                    """
                    UPDATE parts
                    SET job = ?,
                        draft_text = '',
                        sentence_count = 0,
                        accuracy_status = 'ungraded',
                        accuracy_summary = '',
                        accuracy_rationale = '',
                        accuracy_citations = '[]',
                        quote_verifications = '[]',
                        quote_verified_at = NULL,
                        quote_checked_at = NULL,
                        accuracy_checked_at = NULL,
                        last_graded_hash = '',
                        coach_feedback = NULL,
                        coach_seq = coach_seq + 1,
                        coach_checked_at = NULL,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (next_job, now, part_id),
                )
            else:
                sent_cnt = count_academic_sentences(target_draft)
                conn.execute(
                    """
                    UPDATE parts
                    SET job = ?,
                        draft_text = ?,
                        sentence_count = ?,
                        coach_feedback = NULL,
                        coach_seq = coach_seq + 1,
                        coach_checked_at = NULL,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (next_job, target_draft, sent_cnt, now, part_id),
                )

            self._touch_paper(conn, paper_id, now)
            hydrated = self._hydrate_part_conn(conn, part_id)
            rollup = self._get_paragraph_rollup_conn(conn, para_id)
        return {
            "part": hydrated,
            "restored_revision": restored_rev,
            "backup_revision": backup_rev,
            "paragraph_id": para_id,
            "paragraph_rollup": rollup,
        }

    def adopt_part_example(self, part_id: int) -> dict[str, Any]:
        """Snapshot prior draft_text (if non-empty) and adopt `example_text` as the Part's draft_text."""
        now = utc_now_iso()
        with self.write_tx() as conn:
            paper, _, paragraph, part = self._get_part_ancestry_conn(conn, part_id)
            paper_id = int(paper["id"])
            para_id = int(paragraph["id"])
            example_text = (part["example_text"] or "").strip()
            if not example_text:
                raise ValidationError("Part does not have an example to adopt.")

            live_draft = part["draft_text"] or ""
            snap_rev: dict[str, Any] | None = None
            if live_draft.strip():
                snap_rev = self._insert_part_revision_conn(
                    conn,
                    paper_id=paper_id,
                    part_id=part_id,
                    draft_text=live_draft,
                    job_snapshot=part["job"] or "",
                    reason="example_adoption",
                    now=now,
                )

            sent_cnt = count_academic_sentences(example_text)
            conn.execute(
                """
                UPDATE parts
                SET draft_text = ?,
                    sentence_count = ?,
                    coach_feedback = NULL,
                    coach_seq = coach_seq + 1,
                    coach_checked_at = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (example_text, sent_cnt, now, part_id),
            )
            self._touch_paper(conn, paper_id, now)
            hydrated = self._hydrate_part_conn(conn, part_id)
            rollup = self._get_paragraph_rollup_conn(conn, para_id)
        return {
            "part": hydrated,
            "snapshot_revision": snap_rev,
            "paragraph_id": para_id,
            "paragraph_rollup": rollup,
        }

    def update_part(
        self,
        part_id: int,
        *,
        job: str | None = None,
        example_text: str | None = None,
        draft_text: str | None = None,
        position: int | None = None,
        snapshot_reason: str | None = None,
    ) -> dict[str, Any]:
        position = _validate_optional_int(position, "position")
        now = utc_now_iso()
        with self.write_tx() as conn:
            paper, _, paragraph, part = self._get_part_ancestry_conn(conn, part_id)
            next_job = part["job"] if job is None else job.strip()
            next_example = part["example_text"] if example_text is None else example_text.strip()
            if draft_text is None:
                next_draft = part["draft_text"]
            else:
                next_draft = "" if not draft_text.strip() else draft_text
            sent_cnt = count_academic_sentences(next_draft)

            if (
                snapshot_reason
                and draft_text is not None
                and (part["draft_text"] or "").strip()
                and next_draft != (part["draft_text"] or "")
            ):
                self._insert_part_revision_conn(
                    conn,
                    paper_id=int(paper["id"]),
                    part_id=part_id,
                    draft_text=part["draft_text"] or "",
                    job_snapshot=part["job"] or "",
                    reason=snapshot_reason,
                    now=now,
                )

            if draft_text is not None and not next_draft.strip():
                conn.execute(
                    """
                    UPDATE parts
                    SET job = ?,
                        example_text = ?,
                        draft_text = '',
                        sentence_count = 0,
                        accuracy_status = 'ungraded',
                        accuracy_summary = '',
                        accuracy_rationale = '',
                        accuracy_citations = '[]',
                        quote_verifications = '[]',
                        quote_verified_at = NULL,
                        quote_checked_at = NULL,
                        accuracy_checked_at = NULL,
                        last_graded_hash = '',
                        coach_feedback = NULL,
                        coach_seq = coach_seq + 1,
                        coach_checked_at = NULL,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (next_job, next_example, now, part_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE parts
                    SET job = ?,
                        example_text = ?,
                        draft_text = ?,
                        sentence_count = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (next_job, next_example, next_draft, sent_cnt, now, part_id),
                )

            if position is not None:
                self._move_sibling_conn(
                    conn,
                    table="parts",
                    parent_col="paragraph_id",
                    parent_id=paragraph["id"],
                    row_id=part_id,
                    position=position,
                    direction=None,
                )
            self._touch_paper(conn, paper["id"], now)
            return self._hydrate_part_conn(conn, part_id)

    def move_part(
        self,
        part_id: int,
        *,
        position: int | None = None,
        direction: str | None = None,
        target_paragraph_id: int | None = None,
    ) -> dict[str, Any]:
        """Move a Part within its paragraph or atomically reparent it into another paragraph of the same paper."""
        position = _validate_optional_int(position, "position")
        target_paragraph_id = _validate_optional_int(target_paragraph_id, "target_paragraph_id")
        if position is not None and position < 0:
            raise ValidationError("'position' must be >= 0.")
        if direction is not None and not isinstance(direction, str):
            raise ValidationError("'direction' must be 'up' or 'down'.")
        if target_paragraph_id is None and position is None and direction is None:
            raise ValidationError("Move requires 'position', 'direction', or 'target_paragraph_id'.")

        now = utc_now_iso()
        with self.write_tx() as conn:
            paper, _, source_paragraph, _ = self._get_part_ancestry_conn(conn, part_id)
            paper_id = int(paper["id"])
            source_para_id = int(source_paragraph["id"])

            if target_paragraph_id is not None:
                target_para_row = conn.execute(
                    """
                    SELECT pr.id, s.paper_id AS section_paper_id
                    FROM paragraphs pr
                    JOIN sections s ON s.id = pr.section_id
                    WHERE pr.id = ?
                    """,
                    (target_paragraph_id,),
                ).fetchone()
                if target_para_row is None:
                    raise NotFoundError(f"Paragraph {target_paragraph_id} not found.")
                if int(target_para_row["section_paper_id"]) != paper_id:
                    raise ValidationError(
                        f"Cannot move Part {part_id} to paragraph {target_paragraph_id} in a different paper."
                    )
                effective_target_para_id = int(target_para_row["id"])
            else:
                effective_target_para_id = source_para_id

            moved_across_paragraphs = effective_target_para_id != source_para_id
            if moved_across_paragraphs:
                if direction is not None:
                    raise ValidationError(
                        "Cannot combine 'direction' with cross-paragraph 'target_paragraph_id'; use 'position' instead."
                    )
                target_siblings = [
                    int(r["id"])
                    for r in conn.execute(
                        "SELECT id FROM parts WHERE paragraph_id = ? ORDER BY position ASC, id ASC",
                        (effective_target_para_id,),
                    ).fetchall()
                ]
                insert_pos = (
                    len(target_siblings)
                    if position is None
                    else min(position, len(target_siblings))
                )
                conn.execute(
                    """
                    UPDATE parts
                    SET paragraph_id = ?,
                        position = ?,
                        coach_seq = coach_seq + 1,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (effective_target_para_id, insert_pos, now, part_id),
                )
                source_remaining = [
                    int(r["id"])
                    for r in conn.execute(
                        "SELECT id FROM parts WHERE paragraph_id = ? ORDER BY position ASC, id ASC",
                        (source_para_id,),
                    ).fetchall()
                ]
                self._renumber_siblings(
                    conn, "parts", "paragraph_id", source_para_id, source_remaining
                )
                target_siblings.insert(insert_pos, part_id)
                self._renumber_siblings(
                    conn, "parts", "paragraph_id", effective_target_para_id, target_siblings
                )
                conn.execute(
                    "UPDATE paragraphs SET updated_at = ? WHERE id IN (?, ?)",
                    (now, source_para_id, effective_target_para_id),
                )
            else:
                if position is not None or direction is not None:
                    self._move_sibling_conn(
                        conn,
                        table="parts",
                        parent_col="paragraph_id",
                        parent_id=source_para_id,
                        row_id=part_id,
                        position=position,
                        direction=direction,
                    )
                conn.execute("UPDATE parts SET updated_at = ? WHERE id = ?", (now, part_id))
                conn.execute(
                    "UPDATE paragraphs SET updated_at = ? WHERE id = ?",
                    (now, source_para_id),
                )

            self._touch_paper(conn, paper_id, now)
            hydrated_part = self._hydrate_part_conn(conn, part_id)

            source_para_full = conn.execute(
                "SELECT * FROM paragraphs WHERE id = ?",
                (source_para_id,),
            ).fetchone()
            source_para_hydrated = self._hydrate_paragraph_row(
                source_para_full,
                self._get_paragraph_parts_summary_conn(conn, source_para_id),
                include_parts=False,
            )
            if moved_across_paragraphs:
                target_para_full = conn.execute(
                    "SELECT * FROM paragraphs WHERE id = ?",
                    (effective_target_para_id,),
                ).fetchone()
                target_para_hydrated = self._hydrate_paragraph_row(
                    target_para_full,
                    self._get_paragraph_parts_summary_conn(conn, effective_target_para_id),
                    include_parts=False,
                )
            else:
                target_para_hydrated = dict(source_para_hydrated)

        return {
            **hydrated_part,
            "part": hydrated_part,
            "source_paragraph_id": source_para_id,
            "target_paragraph_id": effective_target_para_id,
            "moved_across_paragraphs": moved_across_paragraphs,
            "source_paragraph_rollup": source_para_hydrated["job_rollup"],
            "target_paragraph_rollup": target_para_hydrated["job_rollup"],
            "source_paragraph": source_para_hydrated,
            "target_paragraph": target_para_hydrated,
        }

    def split_part(
        self,
        part_id: int,
        *,
        sentence_index: int | None = None,
        split_at: int | None = None,
        draft_text: str | None = None,
        left_job: str | None = None,
        right_job: str | None = None,
    ) -> dict[str, Any]:
        """Atomically split a Part into two adjacent Parts preserving contiguous 0..N-1 positions."""
        now = utc_now_iso()
        with self.write_tx() as conn:
            paper, _, paragraph, part = self._get_part_ancestry_conn(conn, part_id)
            para_id = int(paragraph["id"])
            paper_id = int(paper["id"])

            source_draft = part["draft_text"] if draft_text is None else draft_text
            left_draft, right_draft = _compute_split_draft(
                source_draft,
                sentence_index=sentence_index,
                split_at=split_at,
            )

            # Non-destructive auto-snapshot of prior draft_text before splitting.
            snapshot_revision = self._insert_part_revision_conn(
                conn,
                paper_id=paper_id,
                part_id=part_id,
                draft_text=source_draft,
                job_snapshot=part["job"] or "",
                reason="split",
                now=now,
            )

            orig_job = (part["job"] or "").strip()
            next_left_job = orig_job if left_job is None else left_job.strip()
            if right_job is not None:
                next_right_job = right_job.strip()
            else:
                next_right_job = f"Continue: {orig_job}" if orig_job else ""

            left_sent_cnt = count_academic_sentences(left_draft)
            right_sent_cnt = count_academic_sentences(right_draft)

            existing_qvs = _safe_json_loads(part["quote_verifications"], [])
            if not isinstance(existing_qvs, list):
                existing_qvs = []
            left_qvs = _filter_quote_verifications_for_draft(existing_qvs, left_draft)
            right_qvs = _filter_quote_verifications_for_draft(existing_qvs, right_draft)

            part_keys = part.keys()
            orig_quote_ts = (
                (part["quote_verified_at"] if "quote_verified_at" in part_keys else None)
                or (part["quote_checked_at"] if "quote_checked_at" in part_keys else None)
                or (part["accuracy_checked_at"] if "accuracy_checked_at" in part_keys else None)
            )
            left_quote_ts = orig_quote_ts if left_qvs else None
            right_quote_ts = orig_quote_ts if right_qvs else None

            conn.execute(
                """
                UPDATE parts
                SET job = ?,
                    draft_text = ?,
                    sentence_count = ?,
                    quote_verifications = ?,
                    quote_verified_at = ?,
                    quote_checked_at = ?,
                    coach_feedback = NULL,
                    coach_seq = coach_seq + 1,
                    coach_checked_at = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    next_left_job,
                    left_draft,
                    left_sent_cnt,
                    json.dumps(left_qvs),
                    left_quote_ts,
                    left_quote_ts,
                    now,
                    part_id,
                ),
            )

            siblings = [
                int(r["id"])
                for r in conn.execute(
                    "SELECT id FROM parts WHERE paragraph_id = ? ORDER BY position ASC, id ASC",
                    (para_id,),
                ).fetchall()
            ]
            cur_idx = siblings.index(part_id)
            insert_pos = cur_idx + 1

            cur = conn.execute(
                """
                INSERT INTO parts (
                    paragraph_id, job, example_text, draft_text,
                    sentence_count, position, quote_verifications,
                    quote_verified_at, quote_checked_at, created_at, updated_at
                ) VALUES (?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    para_id,
                    next_right_job,
                    right_draft,
                    right_sent_cnt,
                    insert_pos,
                    json.dumps(right_qvs),
                    right_quote_ts,
                    right_quote_ts,
                    now,
                    now,
                ),
            )
            new_part_id = int(cur.lastrowid)
            siblings.insert(insert_pos, new_part_id)
            self._renumber_siblings(conn, "parts", "paragraph_id", para_id, siblings)

            # Preserve matching Part-scoped readings on right_part when right_part inherits verified quotes.
            right_doc_ids = {
                str(qv.get("matched_doc_id") or qv.get("doc_id") or "").strip()
                for qv in right_qvs
                if isinstance(qv, dict)
            }
            right_doc_ids.discard("")
            if right_doc_ids:
                ph = ",".join("?" for _ in right_doc_ids)
                matching_part_readings = conn.execute(
                    f"""
                    SELECT * FROM readings
                    WHERE paper_id = ? AND scope_type = 'part' AND scope_id = ? AND doc_id IN ({ph})
                    ORDER BY id ASC
                    """,
                    [paper_id, part_id, *sorted(right_doc_ids)],
                ).fetchall()
                for r_row in matching_part_readings:
                    conn.execute(
                        """
                        INSERT INTO readings (
                            paper_id, scope_type, scope_id, doc_id, doc_title,
                            kind, locator, query_params, content_text, fetched_at
                        ) VALUES (?, 'part', ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            paper_id,
                            new_part_id,
                            r_row["doc_id"],
                            r_row["doc_title"],
                            r_row["kind"],
                            r_row["locator"],
                            r_row["query_params"],
                            r_row["content_text"],
                            r_row["fetched_at"],
                        ),
                    )

            self._touch_paper(conn, paper_id, now)

            left_hydrated = self._hydrate_part_conn(conn, part_id)
            right_hydrated = self._hydrate_part_conn(conn, new_part_id)
            rollup = self._get_paragraph_rollup_conn(conn, para_id)

        return {
            "left_part": left_hydrated,
            "right_part": right_hydrated,
            "parts": [left_hydrated, right_hydrated],
            "snapshot_revision": snapshot_revision,
            "paragraph_id": para_id,
            "paragraph_rollup": rollup,
        }

    def merge_parts(
        self,
        part_id: int,
        *,
        direction: str | None = None,
        target_part_id: int | None = None,
        merged_job: str | None = None,
    ) -> dict[str, Any]:
        """Atomically merge two adjacent Parts in the same paragraph, re-binding absorbed Part readings."""
        if (direction is None) == (target_part_id is None):
            raise ValidationError(
                "Merge requires either 'direction' ('prev' or 'next') or 'target_part_id'."
            )

        norm_dir: str | None = None
        if direction is not None:
            if not isinstance(direction, str):
                raise ValidationError("'direction' must be 'prev' or 'next'.")
            norm_dir = direction.strip().lower()
            if norm_dir not in ("prev", "next"):
                raise ValidationError(
                    f"Invalid merge direction '{direction}'. Expected 'prev' or 'next'."
                )

        if target_part_id is not None:
            if isinstance(target_part_id, bool) or not isinstance(target_part_id, int):
                raise ValidationError("'target_part_id' must be an integer.")
            if target_part_id == part_id:
                raise ValidationError("Cannot merge a Part with itself.")

        now = utc_now_iso()
        with self.write_tx() as conn:
            paper, _, paragraph, _ = self._get_part_ancestry_conn(conn, part_id)
            paper_id = int(paper["id"])
            para_id = int(paragraph["id"])

            sibling_rows = conn.execute(
                "SELECT * FROM parts WHERE paragraph_id = ? ORDER BY position ASC, id ASC",
                (para_id,),
            ).fetchall()
            sibling_ids = [int(r["id"]) for r in sibling_rows]
            cur_idx = sibling_ids.index(part_id)

            if norm_dir is not None:
                if norm_dir == "prev":
                    if cur_idx == 0:
                        raise ValidationError("Cannot merge the first Part with a previous sibling.")
                    other_idx = cur_idx - 1
                else:
                    if cur_idx >= len(sibling_rows) - 1:
                        raise ValidationError("Cannot merge the last Part with a next sibling.")
                    other_idx = cur_idx + 1
            else:
                assert target_part_id is not None
                target_row = conn.execute(
                    "SELECT id, paragraph_id FROM parts WHERE id = ?",
                    (target_part_id,),
                ).fetchone()
                if target_row is None:
                    raise NotFoundError(f"Target Part {target_part_id} not found.")
                if int(target_row["paragraph_id"]) != para_id:
                    raise ValidationError("Cannot merge Parts from different paragraphs.")
                other_idx = sibling_ids.index(target_part_id)
                if abs(cur_idx - other_idx) != 1:
                    raise ValidationError("Can only merge adjacent Parts within the same paragraph.")

            first_idx, second_idx = (
                (cur_idx, other_idx) if cur_idx < other_idx else (other_idx, cur_idx)
            )
            surviving = sibling_rows[first_idx]
            absorbed = sibling_rows[second_idx]
            surviving_id = int(surviving["id"])
            absorbed_id = int(absorbed["id"])

            d1 = (surviving["draft_text"] or "").strip()
            d2 = (absorbed["draft_text"] or "").strip()
            combined_draft = " ".join(chunk for chunk in (d1, d2) if chunk)
            sent_cnt = count_academic_sentences(combined_draft)

            j1 = (surviving["job"] or "").strip()
            j2 = (absorbed["job"] or "").strip()
            if merged_job is not None:
                combined_job = merged_job.strip()
            elif j1 and j2 and j1.lower() != j2.lower():
                combined_job = f"{j1} {j2}" if j1.endswith((".", "!", "?")) else f"{j1}; {j2}"
            else:
                combined_job = j1 or j2

            e1 = (surviving["example_text"] or "").strip()
            e2 = (absorbed["example_text"] or "").strip()
            if e1 and e2 and e1 != e2:
                combined_example = f"{e1} {e2}"
            else:
                combined_example = e1 or e2

            next_coach_seq = max(int(surviving["coach_seq"] or 0), int(absorbed["coach_seq"] or 0)) + 1

            # Re-bind absorbed part's scope_type='part' readings, evaluation_runs, and part_revisions BEFORE deletion.
            # Auto-snapshot both surviving and absorbed prior drafts onto surviving_id so merge is non-destructive.
            cur_rebind_revs = conn.execute(
                """
                UPDATE part_revisions
                SET part_id = ?
                WHERE paper_id = ? AND part_id = ?
                """,
                (surviving_id, paper_id, absorbed_id),
            )
            rebound_revisions_count = int(cur_rebind_revs.rowcount or 0)

            snapshot_revisions: list[dict[str, Any]] = []
            if d1:
                s1 = self._insert_part_revision_conn(
                    conn,
                    paper_id=paper_id,
                    part_id=surviving_id,
                    draft_text=surviving["draft_text"] or "",
                    job_snapshot=j1,
                    reason="merge",
                    now=now,
                )
                if s1 is not None:
                    snapshot_revisions.append(s1)
            if d2:
                s2 = self._insert_part_revision_conn(
                    conn,
                    paper_id=paper_id,
                    part_id=surviving_id,
                    draft_text=absorbed["draft_text"] or "",
                    job_snapshot=j2,
                    reason="merge_absorbed",
                    now=now,
                )
                if s2 is not None:
                    snapshot_revisions.append(s2)

            cur_rebind = conn.execute(
                """
                UPDATE readings
                SET scope_id = ?
                WHERE paper_id = ? AND scope_type = 'part' AND scope_id = ?
                """,
                (surviving_id, paper_id, absorbed_id),
            )
            rebound_readings_count = int(cur_rebind.rowcount or 0)

            cur_rebind_evals = conn.execute(
                """
                UPDATE evaluation_runs
                SET part_id = ?
                WHERE paper_id = ? AND part_id = ?
                """,
                (surviving_id, paper_id, absorbed_id),
            )
            rebound_evaluations_count = int(cur_rebind_evals.rowcount or 0)

            surv_qvs = _safe_json_loads(surviving["quote_verifications"], [])
            abs_qvs = _safe_json_loads(absorbed["quote_verifications"], [])
            if not isinstance(surv_qvs, list):
                surv_qvs = []
            if not isinstance(abs_qvs, list):
                abs_qvs = []
            surv_matched = _filter_quote_verifications_for_draft(surv_qvs, combined_draft)
            abs_matched = _filter_quote_verifications_for_draft(abs_qvs, combined_draft)
            merged_qvs = _filter_quote_verifications_for_draft(surv_qvs + abs_qvs, combined_draft)

            surv_keys = surviving.keys()
            abs_keys = absorbed.keys()
            surv_ts = (
                (surviving["quote_verified_at"] if "quote_verified_at" in surv_keys else None)
                or (surviving["quote_checked_at"] if "quote_checked_at" in surv_keys else None)
                or (surviving["accuracy_checked_at"] if "accuracy_checked_at" in surv_keys else None)
            )
            abs_ts = (
                (absorbed["quote_verified_at"] if "quote_verified_at" in abs_keys else None)
                or (absorbed["quote_checked_at"] if "quote_checked_at" in abs_keys else None)
                or (absorbed["accuracy_checked_at"] if "accuracy_checked_at" in abs_keys else None)
            )
            ts_candidates: list[str] = []
            if surv_matched and surv_ts:
                ts_candidates.append(str(surv_ts))
            if abs_matched and abs_ts:
                ts_candidates.append(str(abs_ts))
            merged_quote_ts = max(ts_candidates) if ts_candidates else None

            if not combined_draft:
                conn.execute(
                    """
                    UPDATE parts
                    SET job = ?,
                        example_text = ?,
                        draft_text = '',
                        sentence_count = 0,
                        accuracy_status = 'ungraded',
                        accuracy_summary = '',
                        accuracy_rationale = '',
                        accuracy_citations = '[]',
                        quote_verifications = '[]',
                        quote_verified_at = NULL,
                        quote_checked_at = NULL,
                        accuracy_checked_at = NULL,
                        last_graded_hash = '',
                        coach_feedback = NULL,
                        coach_seq = ?,
                        coach_checked_at = NULL,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (combined_job, combined_example, next_coach_seq, now, surviving_id),
                )
            else:
                carry_absorbed_accuracy = (
                    surviving["accuracy_status"] == "ungraded"
                    and absorbed["accuracy_status"] in ("green", "yellow", "red")
                )
                if carry_absorbed_accuracy:
                    conn.execute(
                        """
                        UPDATE parts
                        SET job = ?,
                            example_text = ?,
                            draft_text = ?,
                            sentence_count = ?,
                            accuracy_status = ?,
                            accuracy_summary = ?,
                            accuracy_rationale = ?,
                            accuracy_citations = ?,
                            accuracy_checked_at = ?,
                            last_graded_hash = ?,
                            quote_verifications = ?,
                            quote_verified_at = ?,
                            quote_checked_at = ?,
                            coach_feedback = NULL,
                            coach_seq = ?,
                            coach_checked_at = NULL,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            combined_job,
                            combined_example,
                            combined_draft,
                            sent_cnt,
                            absorbed["accuracy_status"],
                            absorbed["accuracy_summary"],
                            absorbed["accuracy_rationale"],
                            absorbed["accuracy_citations"],
                            absorbed["accuracy_checked_at"],
                            absorbed["last_graded_hash"],
                            json.dumps(merged_qvs),
                            merged_quote_ts,
                            merged_quote_ts,
                            next_coach_seq,
                            now,
                            surviving_id,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE parts
                        SET job = ?,
                            example_text = ?,
                            draft_text = ?,
                            sentence_count = ?,
                            quote_verifications = ?,
                            quote_verified_at = ?,
                            quote_checked_at = ?,
                            coach_feedback = NULL,
                            coach_seq = ?,
                            coach_checked_at = NULL,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            combined_job,
                            combined_example,
                            combined_draft,
                            sent_cnt,
                            json.dumps(merged_qvs),
                            merged_quote_ts,
                            merged_quote_ts,
                            next_coach_seq,
                            now,
                            surviving_id,
                        ),
                    )

            conn.execute("DELETE FROM parts WHERE id = ?", (absorbed_id,))
            remaining = [
                int(r["id"])
                for r in conn.execute(
                    "SELECT id FROM parts WHERE paragraph_id = ? ORDER BY position ASC, id ASC",
                    (para_id,),
                ).fetchall()
            ]
            self._renumber_siblings(conn, "parts", "paragraph_id", para_id, remaining)
            self._touch_paper(conn, paper_id, now)

            hydrated_surviving = self._hydrate_part_conn(conn, surviving_id)
            rollup = self._get_paragraph_rollup_conn(conn, para_id)

        return {
            "part": hydrated_surviving,
            "surviving_part_id": surviving_id,
            "absorbed_part_id": absorbed_id,
            "rebound_readings_count": rebound_readings_count,
            "rebound_evaluations_count": rebound_evaluations_count,
            "rebound_revisions_count": rebound_revisions_count,
            "snapshot_revisions": snapshot_revisions,
            "paragraph_id": para_id,
            "paragraph_rollup": rollup,
        }

    def insert_bridge_part(
        self,
        anchor_part_id: int,
        *,
        placement: str = "after",
        job: str = "",
        example_text: str = "",
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Atomically insert a bridge Part immediately before or after `anchor_part_id`."""
        norm_placement = (placement or "after").strip().lower()
        if norm_placement not in ("before", "after"):
            raise ValidationError(
                f"Invalid bridge placement '{placement}'. Expected 'before' or 'after'."
            )
        now = utc_now_iso()
        with self.write_tx() as conn:
            paper, _, paragraph, _ = self._get_part_ancestry_conn(conn, anchor_part_id)
            paper_id = int(paper["id"])
            para_id = int(paragraph["id"])

            siblings = [
                int(r["id"])
                for r in conn.execute(
                    "SELECT id FROM parts WHERE paragraph_id = ? ORDER BY position ASC, id ASC",
                    (para_id,),
                ).fetchall()
            ]
            cur_idx = siblings.index(anchor_part_id)
            insert_pos = cur_idx if norm_placement == "before" else cur_idx + 1

            cur = conn.execute(
                """
                INSERT INTO parts (
                    paragraph_id, job, example_text, draft_text,
                    sentence_count, position, created_at, updated_at
                ) VALUES (?, ?, ?, '', 0, ?, ?, ?)
                """,
                (para_id, (job or "").strip(), (example_text or "").strip(), insert_pos, now, now),
            )
            new_part_id = int(cur.lastrowid)
            siblings.insert(insert_pos, new_part_id)
            self._renumber_siblings(conn, "parts", "paragraph_id", para_id, siblings)
            self._touch_paper(conn, paper_id, now)

            created = self._hydrate_part_conn(conn, new_part_id)
            rollup = self._get_paragraph_rollup_conn(conn, para_id)
        return created, rollup

    def delete_part(self, part_id: int) -> None:
        now = utc_now_iso()
        with self.write_tx() as conn:
            paper, _, paragraph, _ = self._get_part_ancestry_conn(conn, part_id)
            paper_id = int(paper["id"])
            para_id = int(paragraph["id"])
            conn.execute(
                "DELETE FROM readings WHERE paper_id = ? AND scope_type = 'part' AND scope_id = ?",
                (paper_id, part_id),
            )
            conn.execute("DELETE FROM parts WHERE id = ?", (part_id,))
            remaining = [
                int(r["id"])
                for r in conn.execute(
                    "SELECT id FROM parts WHERE paragraph_id = ? ORDER BY position ASC, id ASC",
                    (para_id,),
                ).fetchall()
            ]
            self._renumber_siblings(conn, "parts", "paragraph_id", para_id, remaining)
            self._touch_paper(conn, paper_id, now)

    @classmethod
    def _move_sibling_conn(
        cls,
        conn: sqlite3.Connection,
        *,
        table: str,
        parent_col: str,
        parent_id: int,
        row_id: int,
        position: int | None,
        direction: str | None,
    ) -> None:
        siblings = [
            int(r["id"])
            for r in conn.execute(
                f"SELECT id FROM {table} WHERE {parent_col} = ? ORDER BY position ASC, id ASC",
                (parent_id,),
            ).fetchall()
        ]
        if row_id not in siblings:
            return
        cur_idx = siblings.index(row_id)
        if direction is not None:
            if direction == "up":
                target_idx = max(0, cur_idx - 1)
            elif direction == "down":
                target_idx = min(len(siblings) - 1, cur_idx + 1)
            else:
                raise ValidationError(f"Invalid move direction '{direction}'. Expected 'up' or 'down'.")
        elif position is not None:
            pos_val = _validate_optional_int(position, "position")
            assert pos_val is not None
            target_idx = max(0, min(pos_val, len(siblings) - 1))
        else:
            raise ValidationError("Move requires either 'position' or 'direction'.")

        siblings.pop(cur_idx)
        siblings.insert(target_idx, row_id)
        cls._renumber_siblings(conn, table, parent_col, parent_id, siblings)

    # ------------------------------------------------------------------
    # Coach & Accuracy Persistence (short atomic writes, no lock over HTTP)
    # ------------------------------------------------------------------

    def prepare_coach_request(
        self,
        part_id: int,
        draft_text: str | None,
        seq: int | None,
    ) -> tuple[bool, int, dict[str, Any]]:
        """Atomically advance `coach_seq`, optionally save `draft_text`, and snapshot Part context in one tx.

        Returns `(is_stale, effective_seq, part_context)`.
        """
        now = utc_now_iso()
        with self.write_tx() as conn:
            paper, _, _, part = self._get_part_ancestry_conn(conn, part_id)
            current_seq = int(part["coach_seq"] or 0)

            if seq is not None:
                req_seq = _validate_optional_int(seq, "seq")
                assert req_seq is not None
                if req_seq <= current_seq:
                    hydrated = self._hydrate_part_conn(conn, part_id)
                    return True, req_seq, {"part": hydrated}
                effective_seq = req_seq
            else:
                effective_seq = current_seq + 1

            if draft_text is not None:
                norm_draft = "" if not draft_text.strip() else draft_text
                sent_cnt = count_academic_sentences(norm_draft)
                if not norm_draft:
                    conn.execute(
                        """
                        UPDATE parts
                        SET draft_text = '',
                            sentence_count = 0,
                            accuracy_status = 'ungraded',
                            accuracy_summary = '',
                            accuracy_rationale = '',
                            accuracy_citations = '[]',
                            quote_verifications = '[]',
                            quote_verified_at = NULL,
                            quote_checked_at = NULL,
                            accuracy_checked_at = NULL,
                            last_graded_hash = '',
                            coach_feedback = NULL,
                            coach_seq = ?,
                            coach_checked_at = NULL,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (effective_seq, now, part_id),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE parts
                        SET draft_text = ?,
                            sentence_count = ?,
                            coach_seq = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (norm_draft, sent_cnt, effective_seq, now, part_id),
                    )
                self._touch_paper(conn, paper["id"], now)
            else:
                conn.execute(
                    "UPDATE parts SET coach_seq = ? WHERE id = ?",
                    (effective_seq, part_id),
                )

            # Snapshot context inside the SAME write transaction to avoid TOCTOU races.
            context = self._get_part_context_conn(conn, part_id)
        return False, effective_seq, context

    def get_part_coach_seq(self, part_id: int) -> int:
        """Return the current monotonic `coach_seq` for `part_id` using a short read connection."""
        with self.read_conn() as conn:
            row = conn.execute(
                "SELECT coach_seq FROM parts WHERE id = ?",
                (part_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"Part {part_id} not found.")
            return int(row["coach_seq"] or 0)

    def is_coach_seq_stale(
        self,
        part_id: int,
        effective_seq: int,
        *,
        had_nonempty_draft: bool = False,
        expected_draft_text: str | None = None,
        expected_job: str | None = None,
    ) -> bool:
        """Lightweight read check for whether a newer `coach_seq` or Part edit superseded this run."""
        with self.read_conn() as conn:
            row = conn.execute(
                "SELECT coach_seq, draft_text, job FROM parts WHERE id = ?",
                (part_id,),
            ).fetchone()
            if row is None:
                return True
            current_seq = int(row["coach_seq"] or 0)
            if effective_seq < current_seq:
                return True
            live_draft = row["draft_text"] or ""
            if had_nonempty_draft and not live_draft.strip():
                return True
            if expected_draft_text is not None and live_draft != expected_draft_text:
                return True
            if expected_job is not None and (row["job"] or "") != expected_job:
                return True
            return False

    def save_coach_result(
        self,
        part_id: int,
        effective_seq: int,
        feedback: dict[str, Any],
        *,
        had_nonempty_draft: bool = False,
        expected_draft_text: str | None = None,
        expected_job: str | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        """Save coach feedback only if no newer `coach_seq`, draft edit, or job edit arrived in flight."""
        now = utc_now_iso()
        with self.write_tx() as conn:
            row = conn.execute(
                "SELECT coach_seq, draft_text, job FROM parts WHERE id = ?",
                (part_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"Part {part_id} not found.")
            current_seq = int(row["coach_seq"] or 0)
            live_draft = row["draft_text"] or ""
            draft_cleared = had_nonempty_draft and not live_draft.strip()
            draft_edited = expected_draft_text is not None and live_draft != expected_draft_text
            job_edited = expected_job is not None and (row["job"] or "") != expected_job
            if effective_seq < current_seq or draft_cleared or draft_edited or job_edited:
                return True, self._hydrate_part_conn(conn, part_id)

            conn.execute(
                """
                UPDATE parts
                SET coach_feedback = ?,
                    coach_seq = ?,
                    coach_checked_at = ?
                WHERE id = ?
                """,
                (json.dumps(feedback), effective_seq, now, part_id),
            )
            return False, self._hydrate_part_conn(conn, part_id)

    def record_accuracy_evaluation(
        self,
        *,
        paper_id: int,
        part_id: int,
        graded_hash: str,
        draft_snapshot: str,
        job_snapshot: str,
        provider: str,
        model: str,
        status: str,
        summary: str,
        rationale: str,
        citations: list[Any],
        quote_verifications: list[dict[str, Any]],
        trigger_source: str,
    ) -> tuple[int, dict[str, Any]]:
        """Insert an immutable `evaluation_runs` row and safely update live `parts` accuracy fields."""
        if status not in ("green", "yellow", "red"):
            raise ValidationError(f"Invalid accuracy status '{status}'.")
        now = utc_now_iso()
        citations_json = json.dumps(citations)
        quotes_json = json.dumps(quote_verifications)
        with self.write_tx() as conn:
            paper, section, paragraph, part = self._get_part_ancestry_conn(conn, part_id)
            if int(paper["id"]) != int(paper_id):
                raise ValidationError(f"Part {part_id} does not belong to paper {paper_id}.")

            cur = conn.execute(
                """
                INSERT INTO evaluation_runs (
                    paper_id, part_id, graded_hash, draft_snapshot, job_snapshot,
                    provider, model, status, summary, rationale,
                    citations_json, quote_verifications_json, trigger_source, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    paper_id,
                    part_id,
                    graded_hash,
                    draft_snapshot,
                    job_snapshot,
                    provider,
                    model,
                    status,
                    summary,
                    rationale,
                    citations_json,
                    quotes_json,
                    trigger_source,
                    now,
                ),
            )
            eval_id = int(cur.lastrowid)

            live_draft = part["draft_text"] or ""
            live_job = part["job"] or ""
            if live_draft.strip():
                cascaded = self._get_cascaded_readings_conn(
                    conn,
                    paper["id"],
                    section["id"],
                    paragraph["id"],
                    part["id"],
                )
                live_hash = compute_part_grade_hash(live_draft, live_job, cascaded)
                # Guard against an older concurrent run overwriting an already-fresh verdict on live state.
                stale_over_fresh = (
                    (part["last_graded_hash"] or "") == live_hash
                    and graded_hash != live_hash
                )
                if not stale_over_fresh:
                    # Only replace live quote_verifications when draft did not change mid-flight AND
                    # either we actually ran verification or the draft has no >=20-char direct quotes.
                    same_draft = live_draft == draft_snapshot
                    snapshot_has_quotes = bool(extract_direct_quotes(draft_snapshot, min_length=20))
                    should_update_quotes = same_draft and (
                        bool(quote_verifications) or not snapshot_has_quotes
                    )
                    if should_update_quotes:
                        next_quotes_json = quotes_json
                        next_quote_verified_at = now if quote_verifications else None
                    else:
                        next_quotes_json = part["quote_verifications"]
                        next_quote_verified_at = part["quote_verified_at"]

                    conn.execute(
                        """
                        UPDATE parts
                        SET accuracy_status = ?,
                            accuracy_summary = ?,
                            accuracy_rationale = ?,
                            accuracy_citations = ?,
                            quote_verifications = ?,
                            quote_verified_at = ?,
                            quote_checked_at = ?,
                            accuracy_checked_at = ?,
                            last_graded_hash = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            status,
                            summary,
                            rationale,
                            citations_json,
                            next_quotes_json,
                            next_quote_verified_at,
                            next_quote_verified_at,
                            now,
                            graded_hash,
                            now,
                            part_id,
                        ),
                    )
            hydrated = self._hydrate_part_conn(conn, part_id)
        return eval_id, hydrated

    def save_part_quote_verifications(
        self,
        part_id: int,
        *,
        expected_draft_text: str,
        quote_verifications: list[dict[str, Any]],
    ) -> tuple[bool, dict[str, Any]]:
        """Persist `quote_verifications` and `quote_verified_at` without touching accuracy status or grade hash.

        Returns `(stale, hydrated_part)`. If the Part's live `draft_text` was edited or cleared
        while MCP quote checks were in flight, does NOT overwrite stored badges and returns `stale=True`.
        """
        now = utc_now_iso()
        quotes_json = json.dumps(quote_verifications)
        with self.write_tx() as conn:
            row = conn.execute(
                "SELECT id, draft_text FROM parts WHERE id = ?",
                (part_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"Part {part_id} not found.")

            live_draft = row["draft_text"] or ""
            expected = expected_draft_text or ""
            if live_draft != expected:
                return True, self._hydrate_part_conn(conn, part_id)

            verified_at = now if live_draft.strip() else None
            conn.execute(
                """
                UPDATE parts
                SET quote_verifications = ?,
                    quote_verified_at = ?,
                    quote_checked_at = ?
                WHERE id = ?
                """,
                (quotes_json if live_draft.strip() else "[]", verified_at, verified_at, part_id),
            )
            return False, self._hydrate_part_conn(conn, part_id)

    def list_part_evaluations(self, part_id: int) -> list[dict[str, Any]]:
        with self.read_conn() as conn:
            part = conn.execute("SELECT id FROM parts WHERE id = ?", (part_id,)).fetchone()
            if part is None:
                raise NotFoundError(f"Part {part_id} not found.")
            rows = conn.execute(
                "SELECT * FROM evaluation_runs WHERE part_id = ? ORDER BY id DESC",
                (part_id,),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "paper_id": r["paper_id"],
                "part_id": r["part_id"],
                "graded_hash": r["graded_hash"],
                "draft_snapshot": r["draft_snapshot"],
                "job_snapshot": r["job_snapshot"],
                "provider": r["provider"],
                "model": r["model"],
                "status": r["status"],
                "summary": r["summary"],
                "rationale": r["rationale"],
                "citations": _safe_json_loads(r["citations_json"], []),
                "quote_verifications": _safe_json_loads(r["quote_verifications_json"], []),
                "trigger_source": r["trigger_source"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Readings
    # ------------------------------------------------------------------

    def list_readings(self, paper_id: int, part_id: int | None = None) -> list[dict[str, Any]]:
        with self.read_conn() as conn:
            paper = conn.execute("SELECT id FROM papers WHERE id = ?", (paper_id,)).fetchone()
            if paper is None:
                raise NotFoundError(f"Paper {paper_id} not found.")
            if part_id is not None:
                p_row, sec, para, pt = self._get_part_ancestry_conn(conn, part_id)
                if p_row["id"] != paper_id:
                    raise ValidationError(f"Part {part_id} does not belong to paper {paper_id}.")
                return self._get_cascaded_readings_conn(
                    conn,
                    paper_id,
                    sec["id"],
                    para["id"],
                    pt["id"],
                )
            rows = conn.execute(
                "SELECT * FROM readings WHERE paper_id = ? ORDER BY id ASC",
                (paper_id,),
            ).fetchall()
            hydrated = [self._hydrate_reading_row(r) for r in rows]
            hydrated.sort(key=lambda item: (SCOPE_ORDER.get(item["scope_type"], 99), item["id"]))
            return hydrated

    def get_reading(self, reading_id: int) -> dict[str, Any]:
        with self.read_conn() as conn:
            row = conn.execute("SELECT * FROM readings WHERE id = ?", (reading_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Reading {reading_id} not found.")
            return self._hydrate_reading_row(row)

    def create_reading(
        self,
        *,
        paper_id: int,
        scope_type: str,
        scope_id: int,
        doc_id: str,
        doc_title: str,
        kind: str,
        locator: str,
        content_text: str,
        query_params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_doc_id = (doc_id or "").strip()
        if not clean_doc_id:
            raise ValidationError("Reading doc_id cannot be empty.")
        if kind not in VALID_READING_KINDS:
            raise ValidationError(
                f"Invalid reading kind '{kind}'. Expected pages, concordance, or search."
            )
        now = utc_now_iso()
        with self.write_tx() as conn:
            self._verify_scope_belongs_to_paper_conn(conn, paper_id, scope_type, int(scope_id))
            cur = conn.execute(
                """
                INSERT INTO readings (
                    paper_id, scope_type, scope_id, doc_id, doc_title,
                    kind, locator, query_params, content_text, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    paper_id,
                    scope_type,
                    int(scope_id),
                    clean_doc_id,
                    (doc_title or "").strip(),
                    kind,
                    (locator or "").strip(),
                    json.dumps(query_params or {}),
                    content_text or "",
                    now,
                ),
            )
            reading_id = int(cur.lastrowid)
            self._touch_paper(conn, paper_id, now)
            row = conn.execute("SELECT * FROM readings WHERE id = ?", (reading_id,)).fetchone()
            return self._hydrate_reading_row(row)

    def update_reading(
        self,
        reading_id: int,
        *,
        scope_type: str | None = None,
        scope_id: int | None = None,
        doc_title: str | None = None,
        locator: str | None = None,
        content_text: str | None = None,
        query_params: dict[str, Any] | None = None,
        fetched_at: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self.write_tx() as conn:
            row = conn.execute("SELECT * FROM readings WHERE id = ?", (reading_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Reading {reading_id} not found.")
            paper_id = int(row["paper_id"])
            next_scope_type = row["scope_type"] if scope_type is None else scope_type
            next_scope_id = int(row["scope_id"]) if scope_id is None else int(scope_id)
            self._verify_scope_belongs_to_paper_conn(conn, paper_id, next_scope_type, next_scope_id)

            next_title = row["doc_title"] if doc_title is None else doc_title.strip()
            next_locator = row["locator"] if locator is None else locator.strip()
            next_content = row["content_text"] if content_text is None else content_text
            next_params = (
                row["query_params"] if query_params is None else json.dumps(query_params)
            )
            next_fetched = row["fetched_at"] if fetched_at is None else fetched_at

            conn.execute(
                """
                UPDATE readings
                SET scope_type = ?,
                    scope_id = ?,
                    doc_title = ?,
                    locator = ?,
                    query_params = ?,
                    content_text = ?,
                    fetched_at = ?
                WHERE id = ?
                """,
                (
                    next_scope_type,
                    next_scope_id,
                    next_title,
                    next_locator,
                    next_params,
                    next_content,
                    next_fetched,
                    reading_id,
                ),
            )
            self._touch_paper(conn, paper_id, now)
            updated = conn.execute("SELECT * FROM readings WHERE id = ?", (reading_id,)).fetchone()
            return self._hydrate_reading_row(updated)

    def delete_reading(self, reading_id: int) -> None:
        now = utc_now_iso()
        with self.write_tx() as conn:
            row = conn.execute("SELECT paper_id FROM readings WHERE id = ?", (reading_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Reading {reading_id} not found.")
            conn.execute("DELETE FROM readings WHERE id = ?", (reading_id,))
            self._touch_paper(conn, int(row["paper_id"]), now)
