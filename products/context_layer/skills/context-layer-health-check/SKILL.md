---
name: context-layer-health-check
metadata:
  audience: internal
description: Reviews context wiki quality after deterministic consolidation. Use when recent wiki-miss entries, contradictory or unsupported claims, stale priorities, near-duplicate subjects, or concepts without an owning page need semantic triage.
---

# Context layer health check

Read the recent `wiki-miss:` lines in the dream summaries from the run prompt and use them as the priority signal. Review for contradictory active claims, unsupported conclusions, repeated low-value activity, stale priorities the report cannot detect, near-duplicate subjects, concepts without an owning page, and sources worth backfilling.

Fix what evidence supports. Leave unresolved conflicts as `**Disagreement:**` markers and record remaining work in the run summary. Finish with `task-context-wiki-dream-check` and fix every `lint` finding.

Do not stage changes to `AGENTS.md`, `CLAUDE.md`, generated indexes, `scripts/`, or Space paths. The server owns wiki structure and tooling.
