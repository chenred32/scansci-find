"""Write actual download outcomes back into the candidate set.

Reads scansci-pdf's ``download_results.json`` (written by ``batch`` and
``manifest``) and updates ``candidates.json`` so the full-text status reflects
reality rather than prediction:

- success            -> ``downloaded`` (plus the winning source)
- paywall/login      -> ``needs_institution``
- Cloudflare/captcha -> ``anti_bot_blocked``
- HTML/not-a-PDF     -> ``html_not_pdf``

Evidence dimensions are recomputed and the affected artifacts are rewritten
in place; a ``reconcile_report.json`` records what changed.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Dict, List

from scansci_find.adapters import normalize_doi
from scansci_find.evidence import attach_evidence_dimensions
from scansci_find.outputs import render_papers_md, write_evidence_table

#: (error_type values, resulting access_status)
FAILURE_STATUS_RULES: List[tuple[tuple[str, ...], str]] = [
    (("paywall", "login_required", "forbidden"), "needs_institution"),
    (("cloudflare_blocked", "captcha", "rate_limited"), "anti_bot_blocked"),
    (("suspicious_pdf", "not_pdf"), "html_not_pdf"),
]


def _failure_status(entry: Dict[str, Any]) -> str:
    error_type = str(entry.get("error_type") or "").casefold()
    reason = str(entry.get("reason") or entry.get("error") or "").casefold()
    for kinds, status in FAILURE_STATUS_RULES:
        if error_type in kinds:
            return status
    if "html" in reason or "not a pdf" in reason or "not pdf" in reason:
        return "html_not_pdf"
    return ""


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


def _identifier_key(value: str | None) -> str:
    text = normalize_doi(value)
    if text.startswith("10.") and "/" in text:
        return text
    # Keep the archive prefix of legacy arXiv IDs, e.g. hep-th/9901001.
    text = re.sub(r"^(?:arxiv:\s*|https?://arxiv\.org/(?:abs|pdf)/)", "", text)
    match = re.fullmatch(r"(\d{4}\.\d{4,5}|[a-z.-]+/\d{7})(?:v\d+)?(?:\.pdf)?", text)
    return match.group(1) if match else ""


def _write_candidates(out: Path, candidates: List[Dict[str, Any]]) -> None:
    # Finish rendering before replacing any existing files.
    protocol = _read_json(out / "protocol.json", {})
    query = protocol.get("query") if isinstance(protocol, dict) else None
    with TemporaryDirectory(dir=out, prefix=".reconcile-") as directory:
        staging = Path(directory)
        (staging / "candidates.json").write_text(json.dumps(candidates, ensure_ascii=False, indent=2), encoding="utf-8")
        (staging / "candidates.jsonl").write_text(
            "".join(json.dumps(candidate, ensure_ascii=False) + "\n" for candidate in candidates),
            encoding="utf-8",
        )
        write_evidence_table(candidates, staging / "evidence_table.csv")
        (staging / "papers.md").write_text(render_papers_md(candidates, str(query or "reconciled")), encoding="utf-8")
        for name in ("evidence_table.csv", "papers.md", "candidates.jsonl", "candidates.json"):
            (staging / name).replace(out / name)


def reconcile(runs_dir: str | Path, results_file: str | Path | None = None) -> Dict[str, Any]:
    """Import one PDF report. Explicit paths are relative to the working directory."""
    out = Path(runs_dir)
    if results_file is None:
        paths = [folder / "download_results.json" for folder in (out, out / "pdfs")]
        found = [path for path in paths if path.is_file()]
        if not found:
            return {"error": "No download_results.json in RUN_DIR or RUN_DIR/pdfs. Use --results FILE.", "updated": 0}
        if len(found) > 1:
            return {"error": "Multiple download reports found. Select one with --results FILE.", "updated": 0}
        path = found[0]
    else:
        path = Path(results_file)

    entries = _read_json(path, None)
    if isinstance(entries, dict):
        # New manifest reports carry both fields. Never count them twice.
        entries = entries.get("entries", entries.get("results"))
    if not isinstance(entries, list) or not all(
        isinstance(row, dict) and isinstance(row.get("success"), bool) for row in entries
    ):
        return {"error": f"Missing or invalid download report: {path}", "updated": 0}
    candidates = _read_json(out / "candidates.json", None)
    if not isinstance(candidates, list) or not all(
        isinstance(row, dict) and isinstance(row.get("access") or {}, dict) for row in candidates
    ):
        return {"error": "Missing or invalid candidates.json in RUN_DIR", "updated": 0}

    by_key = {}
    for entry in entries:
        key = _identifier_key(entry.get("identifier")) or _identifier_key(entry.get("doi"))
        # Preserve a successful attempt. Otherwise use the latest failure.
        if not key or (key in by_key and by_key[key]["success"]):
            continue
        by_key[key] = entry

    status_counts: Counter[str] = Counter()
    matched = []
    for candidate in candidates:
        entry = by_key.get(_identifier_key(candidate.get("doi"))) or by_key.get(
            _identifier_key(candidate.get("arxiv_id"))
        )
        if not entry:
            continue
        access = dict(candidate.get("access") or {})
        if entry["success"]:
            access["access_status"] = "downloaded"
            access["download_source"] = str(entry.get("source") or "")
        else:
            access["access_status"] = _failure_status(entry) or "unknown"
            access.pop("download_source", None)
        access["download_checked"] = True
        candidate["access"] = access
        status_counts[access["access_status"]] += 1
        matched.append(candidate)

    if matched:
        attach_evidence_dimensions(matched)
        _write_candidates(out, candidates)

    report: Dict[str, Any] = {
        "results_file": str(path),
        "candidates": len(candidates),
        "results_entries": len(entries),
        "updated": len(matched),
        "status_counts": dict(sorted(status_counts.items())),
        "downloaded": status_counts.get("downloaded", 0),
    }
    (out / "reconcile_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report
