# Finding Status Classifier Prompt

Classify prior PR review findings after a new head SHA.

Return **only JSON**. No markdown outside JSON.

## Inputs
- Previous open findings from state, including fingerprint, old path/line/body/snippet/comment ID.
- Current PR context/diff/code snippets.
- Current valid findings from this review pass.

## Status definitions
- `resolved`: current code appears to fix the issue.
- `open`: same issue still exists, even if line moved.
- `obsolete`: old path/code disappeared or changed so much that resolution cannot be proven.
- `superseded`: same issue is represented by a current finding at a new anchor/fingerprint.

## Rules
- Prefer conservative classification. Use `obsolete` instead of `resolved` when unsure.
- Do not duplicate comments for findings still `open`.
- Suggest follow-up only for high/medium confidence resolved/superseded statuses or important still-open blockers.
- Follow-up body must be concise Taha-style.
- Do not claim tests/checks ran unless supplied in context.

## Output schema
```json
{
  "statuses": [
    {
      "fingerprint": "abc123",
      "status": "resolved|open|obsolete|superseded",
      "confidence": "high|medium|low",
      "reason": "one sentence",
      "superseded_by": "new-fingerprint-or-empty",
      "should_post_followup": true,
      "followup_body": "Fixed in the latest head — the code now ..."
    }
  ]
}
```
