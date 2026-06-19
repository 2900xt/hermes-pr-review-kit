#!/usr/bin/env python3
"""Hermes PR review helper CLI.

This wrapper gives agents deterministic primitives for GitHub PR review:
collecting PR context, mapping unified diffs to valid inline anchors,
tracking idempotency state, maintaining PR summary blocks, finding lifecycle
tracking, and posting reviews/comments via gh.
"""

from __future__ import annotations

import argparse
import datetime as dt
import difflib
import fnmatch
import html
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from summary_lifecycle import (  # noqa: E402
    apply_finding_statuses,
    classify_statuses,
    findings_from_payload,
    fingerprint_finding,
    load_state,
    previous_open_findings,
    replace_summary_block,
    save_state,
    summarize_context,
)

REVIEWABLE_EVENTS = {"opened", "reopened", "synchronize", "ready_for_review", "manual", "cron"}
VALID_REVIEW_EVENTS = {"COMMENT"}
DEFAULT_CHECK_PROFILES = SCRIPT_DIR / "check_profiles.json"


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_json(path: str | Path) -> Any:
    with Path(path).expanduser().open("r", encoding="utf-8") as f:
        return json.load(f)


def write_json(path: str | Path, data: Any) -> None:
    p = Path(path).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write("\n")


def read_text(path: str | Path) -> str:
    return Path(path).expanduser().read_text(encoding="utf-8")


def write_text(path: str | Path, text: str) -> None:
    p = Path(path).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def emit(data: Any) -> None:
    json.dump(data, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def run(cmd: list[str], *, cwd: str | Path | None = None, check: bool = True, timeout: int | None = None) -> subprocess.CompletedProcess[str]:
    p = subprocess.run(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, cwd=cwd, timeout=timeout)
    if check and p.returncode != 0:
        raise SystemExit(f"command failed: {' '.join(cmd)}\n{p.stderr or p.stdout}")
    return p


def run_json(cmd: list[str], *, cwd: str | Path | None = None) -> Any:
    p = run(cmd, cwd=cwd)
    try:
        return json.loads(p.stdout or "null")
    except json.JSONDecodeError as e:
        raise SystemExit(f"command did not return JSON: {' '.join(cmd)}\n{e}\n{p.stdout[:2000]}") from e


def repo_slug(repo: str) -> str:
    return repo.replace("/", "__")


def pr_bucket(state: dict[str, Any], pr: int | str) -> dict[str, Any]:
    reviewed = state.setdefault("reviewed", {})
    bucket = reviewed.setdefault(str(pr), {})
    bucket.setdefault("findings", {})
    return bucket


def gh_pr_body(repo: str, pr: int) -> str:
    return run(["gh", "pr", "view", str(pr), "--repo", repo, "--json", "body", "--jq", ".body"]).stdout


def normalize_review_context(context: dict[str, Any]) -> dict[str, Any]:
    meta = context.get("meta", {})
    if not meta and "title" in context:
        meta = context
    files = context.get("files", []) or meta.get("files", []) or []
    return {**context, "meta": meta, "files": files}


def extract_checks(meta: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for c in meta.get("statusCheckRollup", []) or []:
        if not isinstance(c, dict):
            continue
        out.append({
            "name": c.get("name") or c.get("workflowName") or c.get("context") or "check",
            "status": c.get("status"),
            "conclusion": c.get("conclusion"),
            "workflowName": c.get("workflowName"),
            "detailsUrl": c.get("detailsUrl"),
        })
    return out


def parse_repo_owner_name(repo: str) -> tuple[str, str]:
    parts = repo.split("/", 1)
    if len(parts) != 2:
        raise SystemExit(f"repo must be OWNER/NAME, got {repo!r}")
    return parts[0], parts[1]


def normalize_patch_path(raw: str) -> str:
    if raw.startswith("a/") or raw.startswith("b/"):
        return raw[2:]
    return raw


def parse_hunk_header(line: str) -> tuple[int, int, int, int] | None:
    m = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
    if not m:
        return None
    old_start = int(m.group(1))
    old_count = int(m.group(2) or "1")
    new_start = int(m.group(3))
    new_count = int(m.group(4) or "1")
    return old_start, old_count, new_start, new_count


def parse_unified_diff(patch: str) -> dict[str, list[dict[str, Any]]]:
    """Return commentable lines indexed by file path from a unified diff.

    patch_position is 1-based within the file patch body, matching GitHub's
    legacy position concept; modern posting uses line/side but this remains
    useful for diagnostics.
    """
    files: dict[str, list[dict[str, Any]]] = {}
    current_path: str | None = None
    old_line = new_line = None
    patch_position = 0
    in_hunk = False

    for raw in patch.splitlines():
        if raw.startswith("diff --git "):
            current_path = None
            in_hunk = False
            patch_position = 0
            continue
        if raw.startswith("+++ "):
            path = raw[4:].strip()
            if path == "/dev/null":
                # Deletion-only file; keep path from --- if needed later.
                continue
            current_path = normalize_patch_path(path)
            files.setdefault(current_path, [])
            continue
        if current_path is None:
            continue
        hunk = parse_hunk_header(raw)
        if hunk:
            old_line, _old_count, new_line, _new_count = hunk
            in_hunk = True
            patch_position += 1
            continue
        if not in_hunk:
            continue
        patch_position += 1
        if raw.startswith("\\ No newline"):
            continue
        prefix = raw[:1]
        text = raw[1:] if prefix in {" ", "+", "-"} else raw
        if prefix == "+":
            files[current_path].append({
                "path": current_path,
                "line": new_line,
                "new_line": new_line,
                "old_line": None,
                "side": "RIGHT",
                "change": "added",
                "patch_position": patch_position,
                "text": text,
            })
            assert new_line is not None
            new_line += 1
        elif prefix == "-":
            files[current_path].append({
                "path": current_path,
                "line": old_line,
                "new_line": None,
                "old_line": old_line,
                "side": "LEFT",
                "change": "deleted",
                "patch_position": patch_position,
                "text": text,
            })
            assert old_line is not None
            old_line += 1
        else:
            files[current_path].append({
                "path": current_path,
                "line": new_line,
                "new_line": new_line,
                "old_line": old_line,
                "side": "BOTH",
                "change": "context",
                "patch_position": patch_position,
                "text": text,
            })
            assert old_line is not None and new_line is not None
            old_line += 1
            new_line += 1
    return files


def find_anchor(diff_map: dict[str, list[dict[str, Any]]], path: str, line: int, side: str = "RIGHT") -> dict[str, Any] | None:
    side = side.upper() if side else "RIGHT"
    for entry in diff_map.get(path, []):
        if side == "RIGHT" and entry.get("new_line") == line:
            return {**entry, "side": "RIGHT"}
        if side == "LEFT" and entry.get("old_line") == line:
            return {**entry, "side": "LEFT"}
    return None


def finding_priority(finding: dict[str, Any]) -> str:
    severity = str(finding.get("severity", "")).lower()
    if severity in {"blocker", "major"}:
        return "P1"
    if severity == "minor":
        return "P2"
    return "P3"


def finding_message(finding: dict[str, Any]) -> str:
    body = str(finding.get("body") or finding.get("message") or finding.get("title") or "").strip()
    return re.sub(r"^P[0-3]:\s*", "", body).strip()


def priority_comment(finding: dict[str, Any]) -> str:
    body = finding_message(finding)
    return body if body.startswith(("P0:", "P1:", "P2:", "P3:")) else f"{finding_priority(finding)}: {body}"


def cubic_file_context(finding: dict[str, Any]) -> str:
    context = str(finding.get("file_context") or finding.get("context") or "").strip()
    path = finding.get("path")
    line = finding.get("line") or finding.get("new_line") or finding.get("old_line")
    if context:
        return context
    if path and line:
        return f"{path}:{line}"
    return str(path or "").strip()


def format_comment_body(finding: dict[str, Any]) -> str:
    line = finding.get("line") or finding.get("new_line") or finding.get("old_line")
    path = str(finding.get("path") or "").strip()
    message = finding_message(finding)
    body = priority_comment(finding)
    context = cubic_file_context(finding)
    body += (
        "\nPrompt for AI agents\n"
        f"Check if this issue is valid — if so, understand the root cause and fix it. At {path}, line {line}:\n"
        f"<comment>{html.escape(message)}</comment>\n"
        "<file context>\n\n"
        f"{context}\n\n"
        "</file context>"
    )
    return body


def review_comments_from_findings(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    comments = []
    for f in findings:
        if not f.get("valid_inline", True):
            continue
        body = format_comment_body(f)
        path = f.get("path")
        line = f.get("line") or f.get("new_line") or f.get("old_line")
        side = str(f.get("side") or "RIGHT").upper()
        if path and line and body:
            comments.append({"path": path, "line": int(line), "side": side, "body": body})
    return comments


def build_review_body(findings: list[dict[str, Any]], status_payload: dict[str, Any] | None, summary_text: str | None, checks: list[str] | None = None) -> str:
    if not findings:
        return ""
    files = sorted({str(f.get("path")) for f in findings if f.get("path")})
    score = max(1, min(5, round(sum({"high": 5, "medium": 3, "low": 1}.get(str(f.get("confidence", "medium")).lower(), 3) for f in findings) / len(findings))))
    plural_issue = "issue" if len(findings) == 1 else "issues"
    plural_file = "file" if len(files) == 1 else "files"
    lines = [
        f"{len(findings)} {plural_issue} found across {len(files)} {plural_file}",
        f"Confidence score: {score}/5",
    ]
    for f in findings[:10]:
        path = f.get("path")
        message = finding_message(f)
        lines.append(f"In {path}, {message}")

    lines.extend([
        "",
        "Prompt for AI agents (unresolved issues)",
        "Check if these issues are valid — if so, understand the root cause of each and fix them. If appropriate, use sub-agents to investigate and fix each issue separately.",
    ])
    grouped: dict[str, list[dict[str, Any]]] = {}
    for f in findings[:10]:
        grouped.setdefault(str(f.get("path") or ""), []).append(f)
    for path, fs in grouped.items():
        lines.append(f'<file name="{html.escape(path)}">')
        lines.append("")
        for i, f in enumerate(fs, 1):
            line = f.get("line") or f.get("new_line") or f.get("old_line")
            lines.append(f'<violation number="{i}" location="{html.escape(path)}:{line}">')
            lines.append("")
            lines.append(f"{html.escape(priority_comment(f))}</violation>")
            lines.append("")
        lines.append("</file>")
    lines.extend([
        "Shadow auto-approve: would not auto-approve because issues were found.",
        "",
        "Tip: cubic can generate docs of your entire codebase and keep them up to date. Try it here.",
        "Re-trigger cubic",
    ])
    if status_payload:
        resolved = [s for s in status_payload.get("statuses", []) if s.get("status") == "resolved" and s.get("confidence") != "low"]
        if resolved:
            lines.append(f"Resolved from prior review: {len(resolved)}")
    return "\n".join(lines).strip() + "\n"


def cmd_should_review(args: argparse.Namespace) -> None:
    state = load_state(args.repo, args.state_dir)
    bucket = state.get("reviewed", {}).get(str(args.pr), {})
    events = state.setdefault("events", {})
    event_seen = bool(args.event and events.get(args.event))
    same_head = bucket.get("head_sha") == args.head
    action_ok = args.action in REVIEWABLE_EVENTS if args.action else True
    review = action_ok and not event_seen and not same_head and not args.draft
    reason = "review"
    if args.draft:
        reason = "draft"
    elif not action_ok:
        reason = f"ignored action {args.action}"
    elif event_seen:
        reason = "event already processed"
    elif same_head:
        reason = "head already reviewed"
    emit({"ok": True, "review": review, "reason": reason, "repo": args.repo, "pr": args.pr, "head": args.head})


def cmd_mark_reviewed(args: argparse.Namespace) -> None:
    state = load_state(args.repo, args.state_dir)
    bucket = pr_bucket(state, args.pr)
    bucket["head_sha"] = args.head
    bucket["last_result"] = args.result
    bucket["posted_at"] = utc_now()
    if args.review_id:
        bucket["review_id"] = args.review_id
    if args.event:
        state.setdefault("events", {})[args.event] = "processed"
    if args.findings:
        for f in findings_from_payload(read_json(args.findings)):
            fp = f.get("fingerprint") or fingerprint_finding(f)
            rec = bucket.setdefault("findings", {}).setdefault(fp, {})
            rec.update({
                "fingerprint": fp,
                "status": "open",
                "first_seen_head": rec.get("first_seen_head") or args.head,
                "last_seen_head": args.head,
                "path": f.get("path"),
                "line": f.get("line") or f.get("new_line"),
                "side": f.get("side", "RIGHT"),
                "severity": f.get("severity"),
                "body": f.get("body") or f.get("message", ""),
            })
    path = save_state(args.repo, state, args.state_dir)
    emit({"ok": True, "state_path": str(path), "repo": args.repo, "pr": args.pr, "head": args.head})


def cmd_collect(args: argparse.Namespace) -> None:
    fields = "files,commits,reviews,statusCheckRollup,additions,deletions,body,title,baseRefName,headRefName,headRefOid,author,url,isDraft,createdAt,updatedAt"
    meta = run_json(["gh", "pr", "view", str(args.pr), "--repo", args.repo, "--json", fields])
    diff_patch = run(["gh", "pr", "diff", str(args.pr), "--repo", args.repo, "--patch"]).stdout
    head = meta.get("headRefOid") or args.head
    base = meta.get("baseRefName") or "dev"
    base_sha = None
    merge_base = None
    # Best effort; collection should still work from outside a local clone.
    p_fetch = run(["git", "fetch", "origin", base, "--prune"], check=False)
    if p_fetch.returncode == 0:
        p_base = run(["git", "rev-parse", f"origin/{base}"], check=False)
        if p_base.returncode == 0:
            base_sha = p_base.stdout.strip()
        if head:
            p_mb = run(["git", "merge-base", f"origin/{base}", head], check=False)
            if p_mb.returncode == 0:
                merge_base = p_mb.stdout.strip()
    context = {
        "repo": args.repo,
        "pr": args.pr,
        "meta": meta,
        "files": meta.get("files", []),
        "checks": extract_checks(meta),
        "diff_patch": diff_patch,
        "merge_base": merge_base,
        "base_sha": base_sha,
        "head_sha": head,
        "generated_at": utc_now(),
    }
    if args.out:
        write_json(args.out, context)
    emit({"ok": True, "repo": args.repo, "pr": args.pr, "head_sha": head, "files": len(context["files"]), "out": args.out})


def cmd_changed_files(args: argparse.Namespace) -> None:
    context = normalize_review_context(read_json(args.context))
    files = context.get("files", [])
    paths = [f.get("path") if isinstance(f, dict) else str(f) for f in files]
    emit({"ok": True, "count": len(paths), "files": paths})


def cmd_diff_map(args: argparse.Namespace) -> None:
    context = read_json(args.context)
    diff_patch = context.get("diff_patch") or read_text(args.patch) if args.patch else context.get("diff_patch")
    if not diff_patch:
        raise SystemExit("no diff_patch in context and no --patch provided")
    file_map = parse_unified_diff(diff_patch)
    payload = {
        "repo": context.get("repo"),
        "pr": context.get("pr"),
        "files": file_map,
        "summary": {path: len(lines) for path, lines in file_map.items()},
    }
    if args.out:
        write_json(args.out, payload)
    emit({"ok": True, "files": len(file_map), "anchors": sum(len(v) for v in file_map.values()), "out": args.out})


def cmd_validate_comments(args: argparse.Namespace) -> None:
    context = read_json(args.context)
    diff_patch = context.get("diff_patch") or ""
    diff_map = parse_unified_diff(diff_patch)
    findings = findings_from_payload(read_json(args.findings))
    valid: list[dict[str, Any]] = []
    downgraded: list[dict[str, Any]] = []
    for f in findings:
        path = f.get("path")
        raw_line = f.get("line") or f.get("new_line") or f.get("old_line")
        side = str(f.get("side") or "RIGHT").upper()
        try:
            line = int(raw_line)
        except (TypeError, ValueError):
            line = None
        anchor = find_anchor(diff_map, path, line, side) if path and line else None
        if anchor:
            item = {**f, "line": anchor["line"], "side": anchor["side"], "valid_inline": True, "patch_position": anchor.get("patch_position")}
            valid.append(item)
        else:
            downgraded.append({**f, "valid_inline": False, "downgrade_reason": "line is not present in PR diff"})
    payload = {"findings": valid, "downgraded": downgraded, "counts": {"valid": len(valid), "downgraded": len(downgraded)}}
    if args.out:
        write_json(args.out, payload)
    emit({"ok": True, "valid": len(valid), "downgraded": len(downgraded), "out": args.out})


def cmd_post(args: argparse.Namespace) -> None:
    findings = findings_from_payload(read_json(args.findings)) if args.findings else []
    status_payload = read_json(args.status) if args.status else None
    summary_text = read_text(args.summary) if args.summary else None
    comments = review_comments_from_findings(findings)
    event = "COMMENT"
    if args.event and args.event.upper() != "COMMENT":
        raise SystemExit("pr-review only posts COMMENT reviews by default; approve/request-changes must be done manually outside this wrapper")
    if event not in VALID_REVIEW_EVENTS:
        raise SystemExit(f"invalid review event {event}")
    body = args.body or build_review_body(findings, status_payload, summary_text)
    if not body.strip() and not comments:
        emit({"ok": True, "posted": "skipped", "reason": "no findings or review body", "comments": 0})
        return
    payload: dict[str, Any] = {"commit_id": args.head, "event": event, "body": body}
    if comments:
        payload["comments"] = comments[: args.max_comments]
    if args.dry_run:
        emit({"ok": True, "dry_run": True, "payload": payload, "comments": len(comments)})
        return
    owner, name = parse_repo_owner_name(args.repo)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, suffix=".json") as f:
        json.dump(payload, f)
        tmp_json = f.name
    try:
        p = run(["gh", "api", f"repos/{owner}/{name}/pulls/{args.pr}/reviews", "--method", "POST", "--input", tmp_json], check=False)
    finally:
        Path(tmp_json).unlink(missing_ok=True)
    if p.returncode == 0:
        res = json.loads(p.stdout) if p.stdout.strip() else {}
        emit({"ok": True, "posted": "review", "id": res.get("id"), "url": res.get("html_url")})
        return
    err = p.stderr or p.stdout
    # Own-PR or inline failures: fall back to a plain PR comment so findings land.
    if args.fallback_comment:
        fallback_body = body
        if findings:
            fallback_body += "\nInline findings:\n" + "\n".join(
                f"- `{f.get('path')}:{f.get('line') or f.get('new_line')}` {str(f.get('body') or f.get('message') or '').splitlines()[0]}" for f in findings[: args.max_comments]
            ) + "\n"
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, suffix=".md") as f:
            f.write(fallback_body)
            tmp_md = f.name
        try:
            pc = run(["gh", "pr", "comment", str(args.pr), "--repo", args.repo, "--body-file", tmp_md], check=False)
        finally:
            Path(tmp_md).unlink(missing_ok=True)
        if pc.returncode == 0:
            emit({"ok": True, "posted": "comment", "fallback_from_error": err.strip()[:1000]})
            return
        raise SystemExit(f"review post failed:\n{err}\ncomment fallback failed:\n{pc.stderr or pc.stdout}")
    raise SystemExit(f"review post failed:\n{err}")


def load_check_profiles(path: str | Path | None = None) -> dict[str, list[str]]:
    p = Path(path).expanduser() if path else DEFAULT_CHECK_PROFILES
    if not p.exists():
        return {}
    data = read_json(p)
    # Support both simple {pattern: [commands]} and the richer documented
    # {profiles: [{patterns: [...], commands: [...]}]} format.
    if isinstance(data, dict) and isinstance(data.get("profiles"), list):
        out: dict[str, list[str]] = {}
        for profile in data["profiles"]:
            if not isinstance(profile, dict):
                continue
            commands = [str(x) for x in profile.get("commands", []) if isinstance(x, str)]
            for pattern in profile.get("patterns", []):
                if isinstance(pattern, str):
                    out.setdefault(pattern, [])
                    for cmd in commands:
                        if cmd not in out[pattern]:
                            out[pattern].append(cmd)
        return out
    return {str(k): [str(x) for x in v] for k, v in data.items() if isinstance(v, list)}


def suggested_commands(context: dict[str, Any], profiles: dict[str, list[str]]) -> list[str]:
    files = context.get("files", []) or []
    paths = [f.get("path") if isinstance(f, dict) else str(f) for f in files]
    cmds: list[str] = []
    for pattern, commands in profiles.items():
        if any(fnmatch.fnmatch(path, pattern) for path in paths):
            for cmd in commands:
                if cmd not in cmds:
                    cmds.append(cmd)
    return cmds


def cmd_suggest_checks(args: argparse.Namespace) -> None:
    context = read_json(args.context)
    cmds = suggested_commands(context, load_check_profiles(args.profiles))
    emit({"ok": True, "commands": cmds, "count": len(cmds)})


def cmd_run_checks(args: argparse.Namespace) -> None:
    context = read_json(args.context)
    cmds = suggested_commands(context, load_check_profiles(args.profiles))
    remaining = args.budget_sec
    results = []
    for cmd in cmds:
        if remaining <= 0:
            break
        start = dt.datetime.now(dt.timezone.utc)
        p = run(["bash", "-lc", cmd], check=False, timeout=max(1, min(remaining, args.per_command_timeout)))
        elapsed = int((dt.datetime.now(dt.timezone.utc) - start).total_seconds())
        remaining -= elapsed
        results.append({
            "command": cmd,
            "exit_code": p.returncode,
            "stdout": p.stdout[-4000:],
            "stderr": p.stderr[-4000:],
            "elapsed_sec": elapsed,
        })
    payload = {"checks": results, "generated_at": utc_now()}
    if args.out:
        write_json(args.out, payload)
    emit({"ok": True, "count": len(results), "out": args.out})


def cmd_summarize(args: argparse.Namespace) -> None:
    context = read_json(args.context)
    findings = findings_from_payload(read_json(args.findings)) if args.findings else []
    checks = read_json(args.checks) if args.checks else None
    summary = summarize_context(context, findings, checks)
    if args.out:
        write_text(args.out, summary + "\n")
    emit({"ok": True, "out": args.out, "summary": summary if not args.out else None})


def cmd_update_description(args: argparse.Namespace) -> None:
    summary = read_text(args.summary)
    old_body = read_text(args.body_file) if args.body_file else gh_pr_body(args.repo, args.pr)
    new_body = replace_summary_block(old_body, summary)
    changed = new_body != old_body
    result: dict[str, Any] = {"ok": True, "repo": args.repo, "pr": args.pr, "changed": changed, "dry_run": args.dry_run}
    if args.out:
        write_text(args.out, new_body)
        result["out"] = args.out
    if args.dry_run:
        if args.diff:
            result["diff"] = "".join(difflib.unified_diff(old_body.splitlines(keepends=True), new_body.splitlines(keepends=True), fromfile="current-body", tofile="updated-body"))
        else:
            result["body"] = new_body
        emit(result)
        return
    if not changed:
        result["updated"] = False
        emit(result)
        return
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, suffix=".md") as f:
        f.write(new_body)
        tmp_path = f.name
    try:
        run(["gh", "pr", "edit", str(args.pr), "--repo", args.repo, "--body-file", tmp_path])
    finally:
        Path(tmp_path).unlink(missing_ok=True)
    result["updated"] = True
    emit(result)


def cmd_previous_findings(args: argparse.Namespace) -> None:
    state = load_state(args.repo, args.state_dir)
    findings = previous_open_findings(state, args.pr)
    payload = {"repo": args.repo, "pr": args.pr, "head": args.head, "findings": findings}
    if args.out:
        write_json(args.out, payload)
    emit({"ok": True, "count": len(findings), "out": args.out, **({"findings": findings} if not args.out else {})})


def cmd_classify_finding_status(args: argparse.Namespace) -> None:
    context = read_json(args.context)
    previous_payload = read_json(args.previous)
    current_payload = read_json(args.current)
    previous = findings_from_payload(previous_payload)
    current = findings_from_payload(current_payload)
    payload = classify_statuses(context, previous, current)
    if args.out:
        write_json(args.out, payload)
    emit({"ok": True, "count": len(payload.get("statuses", [])), "out": args.out, **({"statuses": payload.get("statuses", [])} if not args.out else {})})


def cmd_update_finding_status(args: argparse.Namespace) -> None:
    status_payload = read_json(args.status)
    state = load_state(args.repo, args.state_dir)
    state = apply_finding_statuses(state, args.pr, args.head, status_payload)
    path = save_state(args.repo, state, args.state_dir)
    bucket = state.get("reviewed", {}).get(str(args.pr), {})
    emit({"ok": True, "repo": args.repo, "pr": args.pr, "head": args.head, "state_path": str(path), "finding_count": len(bucket.get("findings", {}))})


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pr-review", description="Hermes PR review helper CLI")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("should-review", help="Check idempotency state for a PR head")
    s.add_argument("--repo", required=True); s.add_argument("--pr", required=True, type=int); s.add_argument("--head", required=True)
    s.add_argument("--event"); s.add_argument("--action", default="manual"); s.add_argument("--draft", action="store_true"); s.add_argument("--state-dir")
    s.set_defaults(func=cmd_should_review)

    s = sub.add_parser("mark-reviewed", help="Mark a PR head reviewed after a successful post")
    s.add_argument("--repo", required=True); s.add_argument("--pr", required=True, type=int); s.add_argument("--head", required=True)
    s.add_argument("--result", required=True); s.add_argument("--review-id"); s.add_argument("--event"); s.add_argument("--findings"); s.add_argument("--state-dir")
    s.set_defaults(func=cmd_mark_reviewed)

    s = sub.add_parser("collect", help="Collect PR metadata, checks, files, and unified diff")
    s.add_argument("--repo", required=True); s.add_argument("--pr", required=True, type=int); s.add_argument("--head"); s.add_argument("--out")
    s.set_defaults(func=cmd_collect)

    s = sub.add_parser("changed-files", help="List changed file paths from a context bundle")
    s.add_argument("--context", required=True); s.set_defaults(func=cmd_changed_files)

    s = sub.add_parser("diff-map", help="Parse unified diff into commentable anchors")
    s.add_argument("--context", required=True); s.add_argument("--patch"); s.add_argument("--out"); s.set_defaults(func=cmd_diff_map)

    s = sub.add_parser("validate-comments", help="Validate/downgrade findings against the PR diff")
    s.add_argument("--context", required=True); s.add_argument("--findings", required=True); s.add_argument("--out"); s.set_defaults(func=cmd_validate_comments)

    s = sub.add_parser("post", help="Post a GitHub review, with optional plain-comment fallback")
    s.add_argument("--repo", required=True); s.add_argument("--pr", required=True, type=int); s.add_argument("--head", required=True)
    s.add_argument("--findings"); s.add_argument("--summary"); s.add_argument("--status"); s.add_argument("--body"); s.add_argument("--event")
    s.add_argument("--max-comments", type=int, default=10); s.add_argument("--dry-run", action="store_true"); s.add_argument("--fallback-comment", action="store_true", default=True)
    s.set_defaults(func=cmd_post)

    s = sub.add_parser("suggest-checks", help="Suggest local verification commands from changed files")
    s.add_argument("--context", required=True); s.add_argument("--profiles"); s.set_defaults(func=cmd_suggest_checks)

    s = sub.add_parser("run-checks", help="Run suggested local verification commands within a budget")
    s.add_argument("--context", required=True); s.add_argument("--profiles"); s.add_argument("--budget-sec", type=int, default=300); s.add_argument("--per-command-timeout", type=int, default=300); s.add_argument("--out")
    s.set_defaults(func=cmd_run_checks)

    s = sub.add_parser("summarize", help="Generate a concise AI PR summary markdown block")
    s.add_argument("--context", required=True); s.add_argument("--findings"); s.add_argument("--checks"); s.add_argument("--out"); s.set_defaults(func=cmd_summarize)

    s = sub.add_parser("update-description", help="Insert or replace the Hermes AI summary marker block in a PR body")
    s.add_argument("--repo", required=True); s.add_argument("--pr", required=True, type=int); s.add_argument("--summary", required=True)
    s.add_argument("--dry-run", action="store_true"); s.add_argument("--diff", action="store_true"); s.add_argument("--body-file"); s.add_argument("--out")
    s.set_defaults(func=cmd_update_description)

    s = sub.add_parser("previous-findings", help="Emit previous open/superseded findings from state")
    s.add_argument("--repo", required=True); s.add_argument("--pr", required=True, type=int); s.add_argument("--head", required=True); s.add_argument("--out"); s.add_argument("--state-dir")
    s.set_defaults(func=cmd_previous_findings)

    s = sub.add_parser("classify-finding-status", help="Classify previous findings against current findings")
    s.add_argument("--context", required=True); s.add_argument("--previous", required=True); s.add_argument("--current", required=True); s.add_argument("--out")
    s.set_defaults(func=cmd_classify_finding_status)

    s = sub.add_parser("update-finding-status", help="Persist finding lifecycle statuses to state")
    s.add_argument("--repo", required=True); s.add_argument("--pr", required=True, type=int); s.add_argument("--head", required=True); s.add_argument("--status", required=True); s.add_argument("--state-dir")
    s.set_defaults(func=cmd_update_finding_status)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.func(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
