# PR Review Operations Runbook

## Scope
Self-hosted Hermes multi-agent PR review for `OWNER/REPO` using:
- GitHub webhooks for normal triggering.
- `~/.hermes/scripts/pr-review/pr-review` for deterministic GitHub/diff/state/posting operations.
- Specialist prompts for firmware, frontend, tests/CI, and security/safety.
- A fallback cron reconciler for missed webhook events.

## Webhook subscription draft
After enabling the Hermes webhook platform, create/update a subscription using the prompt in `../prompts/webhook-orchestrator.md`.

Suggested command shape:

```bash
hermes webhook subscribe github-pr-review \
  --events "pull_request" \
  --skills "github-workflows" \
  --deliver telegram \
  --prompt-file .//prompts/webhook-orchestrator.md \
  --description "Webhook-triggered multi-agent GitHub PR reviews"
```

GitHub repo webhook settings:
- Payload URL: Hermes subscription URL.
- Content type: `application/json`.
- Secret: Hermes subscription secret.
- Events: Pull requests.
- Active: enabled.

## Runtime workflow
1. Webhook/cron receives or discovers a PR head SHA.
2. Orchestrator calls `should-review` to enforce idempotency.
3. Wrapper collects PR metadata, diff, files, and checks into a context bundle.
4. Wrapper suggests/runs cheap checks from `check_profiles.json` within a time budget.
5. Specialists return JSON-only findings.
6. Aggregator filters duplicates/noise and preserves only actionable findings.
7. Wrapper validates inline anchors against the diff map.
8. PR summary prompt updates the idempotent description block.
9. Wrapper posts a review/comment with own-PR fallback.
10. State is updated only after successful GitHub posting.

## Fallback cron draft
Use `../prompts/fallback-cron.md` as the cron prompt. It should run every 1–2 hours, query open PRs, skip drafts, call `should-review`, and process at most 3 unreviewed heads per run.

## State and logs
Planned paths:
- State: `~/.hermes/state/pr-review/OWNER__REPO.json`
- Run bundles: `~/.hermes/state/pr-review/runs/OWNER__REPO/<pr>/<head>.json`
- Logs: `~/.hermes/logs/pr-review/YYYY-MM-DD.jsonl`

## Comment policy
- Use exact-line inline comments only after wrapper validation.
- Keep comments short and useful: risk + concrete fix.
- Avoid style nits and generic “add tests” remarks.
- For complex fixes, include a collapsible AI-agent prompt inside the comment body.
- If no actionable findings exist, report what was checked and that no blockers were found.

## Safety rails
- Never merge or push.
- Never print secrets/webhook tokens.
- Never claim verification that did not run.
- Do not post outside the wrapper.
- Own-PR formal review failures must fall back to COMMENT/top-level PR comments.
- Cap inline comments at 10 unless manually overridden.

## Manual verification
```bash
python -m json.tool .//check_profiles.json >/dev/null
```

When the wrapper implementation exists, also verify:

```bash
./bin/pr-review --help
./bin/pr-review should-review --repo OWNER/REPO --pr <n> --head <sha> --event manual-test
./bin/pr-review collect --repo OWNER/REPO --pr <n> --out /tmp/pr-review-<n>.json
python -m json.tool /tmp/pr-review-<n>.json >/dev/null
```
