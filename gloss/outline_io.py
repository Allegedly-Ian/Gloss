"""Structured Markdown and JSON outline importer and full outline JSON exporter."""

from __future__ import annotations

import json
import re
from typing import Any

from .db import ValidationError

_THESIS_LINE_RE = re.compile(r"^\s*(?:[-*>]+\s*)?\*{0,2}Thesis\*{0,2}\s*:\*{0,2}\s*(.+)$", re.IGNORECASE)
_AUTHOR_LINE_RE = re.compile(r"^\s*(?:[-*>]+\s*)?\*{0,2}Author\*{0,2}\s*:\*{0,2}\s*(.+)$", re.IGNORECASE)
_JOB_LINE_RE = re.compile(r"^\s*(?:[-*>]+\s*)?\*{0,2}Job\*{0,2}\s*:\*{0,2}\s*(.+)$", re.IGNORECASE)
_EXAMPLE_LINE_RE = re.compile(r"^\s*(?:[-*>]+\s*)?\*{0,2}Example\*{0,2}\s*:\*{0,2}\s*(.+)$", re.IGNORECASE)
_DRAFT_LINE_RE = re.compile(r"^\s*(?:[-*>]+\s*)?\*{0,2}Draft\*{0,2}\s*:\*{0,2}\s*(.+)$", re.IGNORECASE)

_H1_RE = re.compile(r"^\s*#\s+(.+?)\s*$")
_H2_RE = re.compile(r"^\s*##\s+(.+?)\s*$")
_H3_RE = re.compile(r"^\s*###\s+(.+?)\s*$")
_H4_RE = re.compile(r"^\s*####\s+(.+?)\s*$")
_BULLET_RE = re.compile(r"^(\s*)(?:[-*+]|\d+[.)])\s+(.+?)\s*$")
_PARA_HEADING_PREFIX_RE = re.compile(
    r"^(?:"
    r"(?:Paragraph|Para\.?)\s+\d+(?:\.\d+)*(?:\s*[:\u2013\u2014]\s*|\.(?=\s)\s*|\s+-\s+)"
    r"|(?:Paragraph|Para)(?:\s*[:\u2013\u2014]\s*|\s+-\s+)"
    r"|Para\.\s*(?:[:\u2013\u2014]\s*|-\s+)?"
    r")(.+)$",
    re.IGNORECASE,
)
_BARE_PARA_HEADING_RE = re.compile(
    r"^(?:Paragraph|Para\.?)(?:\s+\d+(?:\.\d+)*)?\s*$",
    re.IGNORECASE,
)
_PART_HEADING_PREFIX_RE = re.compile(
    r"^(?:"
    r"\[Part(?:\s+\d+(?:\.\d+)*)?\]\s*(?:[:.\-\u2013\u2014]\s*)?"
    r"|Part\s+\d+(?:\.\d+)*(?:\s*[:\u2013\u2014]\s*|\.(?=\s)\s*|\s+-\s+)"
    r"|Part(?:\s*[:\u2013\u2014]\s*|\s+-\s+)"
    r")(.+)$",
    re.IGNORECASE,
)
_BARE_PART_HEADING_RE = re.compile(
    r"^(?:Part(?:\s+\d+(?:\.\d+)*)?|\[Part(?:\s+\d+(?:\.\d+)*)?\])\s*$",
    re.IGNORECASE,
)


def parse_outline(content: str | dict[str, Any], fmt: str = "auto") -> dict[str, Any]:
    """Parse a JSON or Markdown outline into `{title, thesis, author, sections: [...]}`."""
    mode = (fmt or "auto").strip().lower()
    if mode not in ("auto", "json", "markdown"):
        raise ValidationError(f"Unsupported outline import format '{fmt}'. Expected auto, json, or markdown.")

    if isinstance(content, dict):
        return _normalize_json_tree(content)

    if not isinstance(content, str) or not content.strip():
        raise ValidationError("Outline content cannot be empty.")

    raw = content.strip()
    if mode == "json" or (mode == "auto" and raw.startswith("{")):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            if mode == "json":
                raise ValidationError(f"Invalid JSON outline: {exc.msg}") from exc
            return _parse_markdown_outline(raw)
        if not isinstance(parsed, dict):
            raise ValidationError("JSON outline root must be an object.")
        return _normalize_json_tree(parsed)

    return _parse_markdown_outline(raw)


def _normalize_json_tree(data: dict[str, Any]) -> dict[str, Any]:
    root = data.get("paper") if isinstance(data.get("paper"), dict) else data
    title = str(root.get("title") or data.get("title") or "").strip()
    if not title:
        raise ValidationError("JSON outline must include a non-empty 'title'.")
    thesis = str(root.get("thesis") or data.get("thesis") or "").strip()
    author = str(root.get("author") or data.get("author") or "").strip()

    raw_sections = data.get("sections")
    if raw_sections is None and isinstance(data.get("paper"), dict):
        raw_sections = data["paper"].get("sections")
    if not isinstance(raw_sections, list):
        raise ValidationError("JSON outline must include a 'sections' array.")

    sections_out: list[dict[str, Any]] = []
    for s_idx, sec in enumerate(raw_sections):
        if not isinstance(sec, dict):
            raise ValidationError(f"Section at index {s_idx} must be an object.")
        sec_title = str(sec.get("title") or f"{s_idx + 1}. Section {s_idx + 1}").strip()
        sec_job = str(sec.get("job") or "").strip()
        raw_paras = sec.get("paragraphs")
        if raw_paras is None:
            raw_paras = []
        if not isinstance(raw_paras, list):
            raise ValidationError(f"Section '{sec_title}' paragraphs must be an array.")

        paras_out: list[dict[str, Any]] = []
        for p_idx, para in enumerate(raw_paras):
            if not isinstance(para, dict):
                raise ValidationError(f"Paragraph {p_idx} in '{sec_title}' must be an object.")
            para_job = str(para.get("job") or "").strip()
            raw_parts = para.get("parts")
            if raw_parts is None:
                raw_parts = []
            if not isinstance(raw_parts, list):
                raise ValidationError(f"Paragraph {p_idx} parts in '{sec_title}' must be an array.")

            parts_out: list[dict[str, Any]] = []
            for pt_idx, pt in enumerate(raw_parts):
                if isinstance(pt, str):
                    parts_out.append({"job": pt.strip(), "example_text": "", "draft_text": ""})
                elif isinstance(pt, dict):
                    parts_out.append(
                        {
                            "job": str(pt.get("job") or "").strip(),
                            "example_text": str(pt.get("example_text") or pt.get("example") or "").strip(),
                            "draft_text": str(pt.get("draft_text") or pt.get("draft") or "").strip(),
                        }
                    )
                else:
                    raise ValidationError(f"Part {pt_idx} in paragraph {p_idx} must be an object or string.")
            if not parts_out:
                parts_out.append({"job": para_job or "Develop this paragraph's argument.", "example_text": "", "draft_text": ""})
            paras_out.append({"job": para_job, "parts": parts_out})

        if not paras_out:
            paras_out.append(
                {
                    "job": sec_job or f"Develop {sec_title}.",
                    "parts": [{"job": sec_job or f"Open {sec_title}.", "example_text": "", "draft_text": ""}],
                }
            )
        sections_out.append({"title": sec_title, "job": sec_job, "paragraphs": paras_out})

    if not sections_out:
        raise ValidationError("Outline must define at least one section.")

    return {
        "title": title,
        "thesis": thesis,
        "author": author,
        "sections": sections_out,
    }


def _parse_markdown_outline(raw: str) -> dict[str, Any]:
    title = ""
    thesis = ""
    author = ""
    sections: list[dict[str, Any]] = []
    cur_section: dict[str, Any] | None = None
    cur_para: dict[str, Any] | None = None
    cur_part: dict[str, Any] | None = None
    active_scope = "paper"

    for raw_line in raw.splitlines():
        line = raw_line.rstrip()
        if not line.strip():
            continue

        m_h1 = _H1_RE.match(line)
        if m_h1 and not title:
            title = m_h1.group(1).strip()
            active_scope = "paper"
            continue

        m_h2 = _H2_RE.match(line)
        if m_h2:
            cur_section = {
                "title": m_h2.group(1).strip(),
                "job": "",
                "paragraphs": [],
            }
            sections.append(cur_section)
            cur_para = None
            cur_part = None
            active_scope = "section"
            continue

        m_h3 = _H3_RE.match(line)
        if m_h3:
            if cur_section is None:
                cur_section = {"title": "1. Section 1", "job": "", "paragraphs": []}
                sections.append(cur_section)
            heading_text = m_h3.group(1).strip()
            m_pjob = _PARA_HEADING_PREFIX_RE.match(heading_text)
            if m_pjob:
                para_job = m_pjob.group(1).strip()
            elif _BARE_PARA_HEADING_RE.match(heading_text):
                para_job = ""
            else:
                para_job = heading_text
            cur_para = {"job": para_job, "parts": []}
            cur_section["paragraphs"].append(cur_para)
            cur_part = None
            active_scope = "paragraph"
            continue

        m_h4 = _H4_RE.match(line)
        if m_h4:
            if cur_section is None:
                cur_section = {"title": "1. Section 1", "job": "", "paragraphs": []}
                sections.append(cur_section)
            if cur_para is None:
                cur_para = {"job": cur_section["job"] or "", "parts": []}
                cur_section["paragraphs"].append(cur_para)
            h4_text = m_h4.group(1).strip()
            m_pt = _PART_HEADING_PREFIX_RE.match(h4_text)
            if m_pt:
                pt_job = m_pt.group(1).strip()
            elif _BARE_PART_HEADING_RE.match(h4_text):
                pt_job = ""
            else:
                pt_job = h4_text
            cur_part = {"job": pt_job, "example_text": "", "draft_text": ""}
            cur_para["parts"].append(cur_part)
            active_scope = "part"
            continue

        m_thesis = _THESIS_LINE_RE.match(line)
        if m_thesis and active_scope == "paper":
            thesis = m_thesis.group(1).strip()
            continue

        m_author = _AUTHOR_LINE_RE.match(line)
        if m_author and active_scope == "paper":
            author = m_author.group(1).strip()
            continue

        m_example = _EXAMPLE_LINE_RE.match(line)
        if m_example and cur_part is not None:
            cur_part["example_text"] = m_example.group(1).strip()
            continue

        m_draft = _DRAFT_LINE_RE.match(line)
        if m_draft and cur_part is not None:
            cur_part["draft_text"] = m_draft.group(1).strip()
            continue

        m_job = _JOB_LINE_RE.match(line)
        if m_job:
            job_val = m_job.group(1).strip()
            # Distinguish `- Job: ...` as a Part bullet under a paragraph when paragraph already has a job,
            # vs metadata `Job: ...` directly under a section/paragraph/part heading.
            is_bullet = bool(_BULLET_RE.match(line))
            if active_scope == "section" and cur_section is not None and not cur_section["job"]:
                cur_section["job"] = job_val
                continue
            if active_scope == "paragraph" and cur_para is not None and not cur_para["job"] and not is_bullet:
                cur_para["job"] = job_val
                continue
            if active_scope == "part" and cur_part is not None and not cur_part["job"] and not is_bullet:
                cur_part["job"] = job_val
                continue
            # Otherwise treat `- Job: ...` under a paragraph/section as a new Part box!
            if cur_section is None:
                cur_section = {"title": "1. Section 1", "job": "", "paragraphs": []}
                sections.append(cur_section)
            if cur_para is None:
                cur_para = {"job": cur_section["job"] or "", "parts": []}
                cur_section["paragraphs"].append(cur_para)
            cur_part = {"job": job_val, "example_text": "", "draft_text": ""}
            cur_para["parts"].append(cur_part)
            active_scope = "part"
            continue

        m_bullet = _BULLET_RE.match(line)
        if m_bullet:
            bullet_text = m_bullet.group(2).strip()
            m_pt_prefix = _PART_HEADING_PREFIX_RE.match(bullet_text)
            if m_pt_prefix:
                bullet_text = m_pt_prefix.group(1).strip()
            if cur_section is None:
                cur_section = {"title": "1. Section 1", "job": "", "paragraphs": []}
                sections.append(cur_section)
            if cur_para is None:
                cur_para = {"job": cur_section["job"] or "", "parts": []}
                cur_section["paragraphs"].append(cur_para)
            cur_part = {"job": bullet_text, "example_text": "", "draft_text": ""}
            cur_para["parts"].append(cur_part)
            active_scope = "part"
            continue

        # Fallback: first non-empty line before any headings becomes paper title if no `# Title` was used.
        if not title and not sections:
            title = line.strip()

    if not title:
        title = "Imported Philosophy Outline"
    if not sections:
        raise ValidationError(
            "Markdown outline did not contain any sections or parts. Use `## Section Title`, `### Paragraph`, and `- Part job` bullets."
        )

    return _normalize_json_tree(
        {
            "title": title,
            "thesis": thesis,
            "author": author,
            "sections": sections,
        }
    )


def export_outline_json(paper_tree: dict[str, Any]) -> str:
    """Serialize a hydrated paper tree into a clean portable JSON outline."""
    payload = {
        "format": "gloss-outline-v1",
        "title": paper_tree.get("title", ""),
        "thesis": paper_tree.get("thesis", ""),
        "author": paper_tree.get("author", ""),
        "sections": [
            {
                "title": sec.get("title", ""),
                "job": sec.get("job", ""),
                "position": sec.get("position", s_idx),
                "paragraphs": [
                    {
                        "job": para.get("job", ""),
                        "position": para.get("position", p_idx),
                        "parts": [
                            {
                                "job": pt.get("job", ""),
                                "example_text": pt.get("example_text", ""),
                                "draft_text": pt.get("draft_text", ""),
                                "sentence_count": pt.get("sentence_count", 0),
                                "position": pt.get("position", pt_idx),
                                "accuracy_status": pt.get("accuracy_status", "ungraded"),
                                "accuracy_summary": pt.get("accuracy_summary", ""),
                            }
                            for pt_idx, pt in enumerate(para.get("parts", []))
                        ],
                    }
                    for p_idx, para in enumerate(sec.get("paragraphs", []))
                ],
            }
            for s_idx, sec in enumerate(paper_tree.get("sections", []))
        ],
    }
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
