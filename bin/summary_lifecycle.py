#!/usr/bin/env python3
"""PR description summary and finding lifecycle helpers for pr-review.

Integration points:
- pr_review.py imports these helpers for the summarize/update-description and
  previous-findings/classify-finding-status/update-finding-status commands.
- Future posting code should call ``fingerprint_finding`` for each candidate
  finding and skip inline re-comments when ``is_duplicate_open_finding`` returns
  true for the PR state.
- Future GitHub follow-up posting should use ``statuses[].should_post_followup``
  and then record a posted marker in the finding's ``followups`` list to remain
  idempotent.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

START_MARKER = "<!-- hermes-ai-pr-summary:start -->"
END_MARKER = "<!-- hermes-ai-pr-summary:end -->"
VALID_STATUSES = {"open", "resolved", "obsolete", "superseded"}
VALID_CONFIDENCE = {"high", "medium", "low"}


def utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def repo_state_path(repo: str, state_dir: str | Path | None = None) -> Path:
    root = Path(state_dir).expanduser() if state_dir else Path.home() / ".hermes" / "state" / "pr-review"
    return root / f"{repo.replace('/', '__')}.json"


def load_state(repo: str, state_dir: str | Path | None = None) -> dict[str, Any]:
    path = repo_state_path(repo, state_dir)
    if not path.exists():
        return {"repo": repo, "reviewed": {}, "events": {}}
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    data.setdefault("repo", repo)
    data.setdefault("reviewed", {})
    data.setdefault("events", {})
    return data


def save_state(repo: str, state: dict[str, Any], state_dir: str | Path | None = None) -> Path:
    path = repo_state_path(repo, state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)
    return path


def normalize_text(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def fingerprint_finding(finding: dict[str, Any]) -> str:
    path = finding.get("path", "")
    line = finding.get("line", finding.get("new_line", ""))
    severity = finding.get("severity", "")
    body = normalize_text(finding.get("body", finding.get("message", "")))
    raw = f"{path}:{line}:{severity}:{body}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def body_hash(finding: dict[str, Any]) -> str:
    return hashlib.sha256(normalize_text(finding.get("body", finding.get("message", ""))).encode("utf-8")).hexdigest()[:16]


def enrich_finding(finding: dict[str, Any]) -> dict[str, Any]:
    out = dict(finding)
    out.setdefault("fingerprint", fingerprint_finding(out))
    out.setdefault("body_hash", body_hash(out))
    return out


def findings_from_payload(payload: Any) -> list[dict[str, Any]]:
    if payload is None:
        return []
    if isinstance(payload, list):
        raw = payload
    elif isinstance(payload, dict):
        for key in ("findings", "comments", "valid_findings", "items"):
            if isinstance(payload.get(key), list):
                raw = payload[key]
                break
        else:
            raw = []
    else:
        raw = []
    return [enrich_finding(x) for x in raw if isinstance(x, dict)]


def replace_summary_block(body: str | None, summary_markdown: str) -> str:
    """Replace exactly one Hermes summary block, or append one if missing.

    Text outside the first complete marker pair is preserved byte-for-byte except
    for appending two newlines when no marker exists.
    """
    body = body or ""
    summary = summary_markdown.strip("\n")
    block = f"{START_MARKER}\n{summary}\n{END_MARKER}"
    start = body.find(START_MARKER)
    end = body.find(END_MARKER, start + len(START_MARKER)) if start != -1 else -1
    if start != -1 and end != -1:
        end += len(END_MARKER)
        return body[:start] + block + body[end:]
    if body.strip():
        return body.rstrip("\n") + "\n\n" + block
    return block


def summarize_context(context: dict[str, Any], findings: list[dict[str, Any]], checks: Any | None = None) -> str:
    meta = context.get("meta", {}) if isinstance(context, dict) else {}
    title = meta.get("title") or context.get("title") or f"PR {context.get('pr', '')}".strip()
    files = context.get("files", []) if isinstance(context, dict) else []
    checks = checks if checks is not None else context.get("checks", [])
    head = meta.get("headRefOid") or context.get("head_sha") or context.get("head") or "unknown head"

    bullets: list[str] = []
    if isinstance(files, list) and files:
        paths = [str(f.get("path", f)) for f in files[:6]]
        more = "" if len(files) <= 6 else f" and {len(files) - 6} more"
        bullets.append(f"- Touches {len(files)} file(s): {', '.join(paths)}{more}.")
    else:
        bullets.append("- No changed-file list was available in the collected context.")

    by_sev: dict[str, int] = {}
    for finding in findings:
        sev = str(finding.get("severity", "unspecified"))
        by_sev[sev] = by_sev.get(sev, 0) + 1
    if by_sev:
        sev_text = ", ".join(f"{v} {k}" for k, v in sorted(by_sev.items()))
        bullets.append(f"- Current review findings: {sev_text}.")
    else:
        bullets.append("- Current automated review found no validated findings.")

    check_lines: list[str] = []
    if isinstance(checks, dict):
        checks_iter = checks.get("checks", checks.get("statusCheckRollup", []))
    else:
        checks_iter = checks
    if isinstance(checks_iter, list):
        for check in checks_iter[:5]:
            if isinstance(check, dict):
                name = check.get("name") or check.get("context") or check.get("workflowName") or "check"
                conclusion = check.get("conclusion") or check.get("state") or check.get("status") or "unknown"
                check_lines.append(f"- {name}: {conclusion}")
    if not check_lines:
        check_lines.append("- No check results were provided to the summarizer.")

    risk_lines = []
    if findings:
        for finding in findings[:4]:
            loc = f"{finding.get('path', 'unknown')}:{finding.get('line', finding.get('new_line', '?'))}"
            risk_lines.append(f"- {finding.get('severity', 'finding')} at {loc}: {str(finding.get('body', 'review finding')).splitlines()[0][:140]}")
    else:
        risk_lines.append("- Review focus should remain on changed behavior and any unreported CI failures.")

    return "\n".join([
        "## AI Review Summary",
        "",
        "**What changed**",
        f"- {title}",
        *bullets[:3],
        "",
        "**Risk / review focus**",
        *risk_lines[:4],
        "",
        "**Verification observed**",
        *check_lines[:5],
        "",
        f"_Last updated by Hermes for `{head}`._",
    ])


def pr_bucket(state: dict[str, Any], pr: int | str) -> dict[str, Any]:
    reviewed = state.setdefault("reviewed", {})
    bucket = reviewed.setdefault(str(pr), {})
    bucket.setdefault("findings", {})
    return bucket


def previous_open_findings(state: dict[str, Any], pr: int | str) -> list[dict[str, Any]]:
    bucket = pr_bucket(state, pr)
    out = []
    for fp, rec in bucket.get("findings", {}).items():
        status = rec.get("status", "open")
        if status in {"open", "superseded"}:
            item = dict(rec)
            item.setdefault("fingerprint", fp)
            out.append(item)
    return out


def is_duplicate_open_finding(state: dict[str, Any], pr: int | str, finding: dict[str, Any]) -> bool:
    fp = enrich_finding(finding)["fingerprint"]
    rec = pr_bucket(state, pr).get("findings", {}).get(fp)
    return bool(rec and rec.get("status", "open") == "open")


def classify_statuses(context: dict[str, Any], previous: list[dict[str, Any]], current: list[dict[str, Any]]) -> dict[str, Any]:
    current_by_fp = {f["fingerprint"]: f for f in current}
    current_by_body = {}
    for f in current:
        current_by_body.setdefault(f.get("body_hash") or body_hash(f), []).append(f)
    paths = set()
    for f in context.get("files", []) if isinstance(context, dict) else []:
        if isinstance(f, dict) and f.get("path"):
            paths.add(f["path"])
        elif isinstance(f, str):
            paths.add(f)

    statuses = []
    for old in previous:
        fp = old.get("fingerprint") or fingerprint_finding(old)
        if fp in current_by_fp:
            statuses.append({
                "fingerprint": fp,
                "status": "open",
                "confidence": "high",
                "reason": "The same finding fingerprint is present in the current review results.",
                "should_post_followup": False,
                "followup_body": "",
            })
            continue
        body_matches = current_by_body.get(old.get("body_hash") or body_hash(old), [])
        if body_matches:
            statuses.append({
                "fingerprint": fp,
                "status": "superseded",
                "confidence": "medium",
                "reason": "A finding with the same normalized body is present at a different anchor.",
                "superseded_by": body_matches[0]["fingerprint"],
                "should_post_followup": False,
                "followup_body": "",
            })
            continue
        old_path = old.get("path")
        obsolete = bool(paths and old_path and old_path not in paths)
        status = "obsolete" if obsolete else "resolved"
        statuses.append({
            "fingerprint": fp,
            "status": status,
            "confidence": "medium",
            "reason": "The previous finding no longer appears in current validated findings." if not obsolete else "The old path is not present in the current changed-file set.",
            "should_post_followup": status == "resolved",
            "followup_body": "Fixed in the latest head." if status == "resolved" else "",
        })
    return {"statuses": statuses, "current_findings": current, "generated_at": utc_now()}


def apply_finding_statuses(state: dict[str, Any], pr: int | str, head: str, status_payload: dict[str, Any]) -> dict[str, Any]:
    bucket = pr_bucket(state, pr)
    bucket["head_sha"] = head
    bucket["finding_status_updated_at"] = utc_now()
    findings = bucket.setdefault("findings", {})

    for current in findings_from_payload(status_payload.get("current_findings", [])):
        fp = current["fingerprint"]
        rec = findings.setdefault(fp, {})
        rec.update({
            "status": "open",
            "first_seen_head": rec.get("first_seen_head") or head,
            "last_seen_head": head,
            "path": current.get("path"),
            "line": current.get("line", current.get("new_line")),
            "severity": current.get("severity"),
            "body_hash": current.get("body_hash") or body_hash(current),
            "body": current.get("body", current.get("message", "")),
        })

    for entry in status_payload.get("statuses", []):
        if not isinstance(entry, dict):
            continue
        fp = entry.get("fingerprint")
        status = entry.get("status")
        confidence = entry.get("confidence", "medium")
        if not fp or status not in VALID_STATUSES or confidence not in VALID_CONFIDENCE:
            continue
        if confidence == "low":
            continue
        rec = findings.setdefault(fp, {"fingerprint": fp})
        previous_status = rec.get("status", "open")
        rec["status"] = status
        rec["last_classified_head"] = head
        rec["last_status_reason"] = entry.get("reason", "")
        if status == "open":
            rec["last_seen_head"] = head
        elif status == "resolved":
            rec.setdefault("resolved_at_head", head)
            rec.setdefault("resolved_at", utc_now())
        elif status == "obsolete":
            rec.setdefault("obsolete_at_head", head)
            rec.setdefault("obsolete_at", utc_now())
        elif status == "superseded":
            rec["superseded_by"] = entry.get("superseded_by")
        if entry.get("should_post_followup"):
            # Mark intent only; actual GitHub posting layer should replace this
            # with a posted comment id. Keeps repeated classification idempotent.
            followups = rec.setdefault("followups", [])
            key = {"head": head, "status": status, "body": entry.get("followup_body", "")}
            if key not in followups and previous_status != status:
                followups.append(key)
    return state
