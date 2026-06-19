# Hermes PR Review Kit

A small, self-hosted AI PR review toolkit built around Hermes Agent, GitHub webhooks, `gh`, and deterministic diff tooling.

This repo contains the markdown prompts, config, and wrapper scripts used to run concise AI PR reviews with:

- webhook-triggered review orchestration
- normalized PR context collection via `gh`
- unified-diff anchor validation before inline comments
- concise GitHub review comments
- copyable AI-agent fix prompts inside `<details>` blocks using fenced `text` code blocks
- idempotent AI summary blocks appended to PR descriptions
- finding lifecycle tracking across new commits
- own-PR fallback to normal comments when GitHub blocks formal reviews
- changed-file-based local verification suggestions

## Layout

```text
bin/
  pr-review              # shell entrypoint
  pr_review.py           # wrapper CLI around gh/git/diff/state/posting
  summary_lifecycle.py   # PR summary + finding lifecycle helpers
  check_profiles.json    # changed-file -> verification command profiles
prompts/
  orchestrator.md
  webhook-orchestrator.md
  firmware.md
  frontend.md
  tests-ci.md
  security-safety.md
  aggregator.md
  pr-summary.md
  finding-status.md
  fallback-cron.md
docs/
  OPERATIONS.md
```

## Requirements

- Python 3.10+
- Git
- GitHub CLI (`gh`) authenticated with repo access
- Hermes Agent for webhook/subagent orchestration

Optional, depending on your repo's check profiles:

- Node.js
- PlatformIO
- project-specific compilers/test runners

## Quick start

```bash
git clone https://github.com/2900xt/hermes-pr-review-kit.git
cd hermes-pr-review-kit
chmod +x bin/pr-review
python3 -m py_compile bin/pr_review.py bin/summary_lifecycle.py
./bin/pr-review --help
```

Collect context for a PR:

```bash
./bin/pr-review collect --repo OWNER/REPO --pr 123 --out /tmp/pr123.context.json
./bin/pr-review diff-map --context /tmp/pr123.context.json --out /tmp/pr123.diffmap.json
./bin/pr-review suggest-checks --context /tmp/pr123.context.json
```

Validate findings before posting inline comments:

```bash
./bin/pr-review validate-comments   --context /tmp/pr123.context.json   --findings /tmp/findings.json   --out /tmp/findings.valid.json
```

Dry-run a review payload:

```bash
./bin/pr-review post   --repo OWNER/REPO   --pr 123   --head <head-sha>   --findings /tmp/findings.valid.json   --event COMMENT   --dry-run
```

## Comment style

Inline comments should stay short and concrete:

```md
This still shows off-boot events for single-boot CSVs because `activeBoot` stays `"all"` when the selector is hidden. Treat the sole loaded boot as the active log for filtering.
```

For complex fixes, include a copyable prompt:

````md
<details><summary>AI agent prompt</summary>

```text
Patch the single-boot event filtering bug. Inspect tools/tpstatus-viewer/app.js, add a fixture for one loaded boot plus off-boot events, and verify only the loaded log's events render.
```

</details>
````

## PR description summary blocks

`update-description` preserves the human-written PR body and inserts/replaces exactly one marker block:

```md
<!-- hermes-ai-pr-summary:start -->
## AI Review Summary
...
<!-- hermes-ai-pr-summary:end -->
```

## Webhook pattern

Use Hermes webhooks to trigger `prompts/webhook-orchestrator.md`, then have the agent call `bin/pr-review` for all brittle mechanics. Agents should reason; the wrapper should own GitHub API calls, diff anchors, state, and posting.

## Security notes

- Do not commit webhook secrets, GitHub tokens, or project passwords.
- Prefer repo/org secrets or environment variables for credentials.
- Treat debug logs as potentially sensitive if they include request payloads.
- Always use `--dry-run` before enabling automated posting in a new repo.

## License

MIT
