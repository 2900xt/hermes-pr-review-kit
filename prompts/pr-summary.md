# PR Summary Prompt

Create the short AI summary block for a `OWNER/REPO` PR description.

Return markdown only for the content inside the marker block body. Do not include extra commentary.

## Inputs
- PR context JSON from `pr-review collect`.
- Valid findings JSON.
- Checks JSON / GitHub check rollup.
- Head SHA.

## Marker contract handled by wrapper
The wrapper will place your markdown between:

```md
<!-- hermes-ai-pr-summary:start -->
...
<!-- hermes-ai-pr-summary:end -->
```

## Required format
```md
## AI Review Summary

**What changed**
- ...

**Risk / review focus**
- ...

**Verification observed**
- ...

_Last updated by Hermes for `<head-sha>`._
```

## Rules
- Max ~12 bullets total.
- Preserve the PR author's body; only the wrapper edits the marker block.
- Mention only verification that actually ran or was queried from GitHub checks.
- If no checks ran, say `No local checks were run by Hermes for this pass.`
- Be concrete and concise. No marketing summary.
- If findings exist, summarize risk without shaming; if none, say no blockers were found in reviewed areas.
