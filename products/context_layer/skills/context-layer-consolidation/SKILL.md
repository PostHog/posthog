---
name: context-layer-consolidation
metadata:
  audience: internal
description: Keep the context wiki coherent using the deterministic lint report queue
---

# Context layer consolidation

Start with `task-context-wiki-dream-check`. Work its findings in the dream's draft before publishing.

Only stage sourced Markdown content under `org/`, `areas/`, `decisions/`, and existing project overview, Space, and Slack channel pages. Never stage changes to repository instructions, generated indexes, or `scripts/`; report structural failures in the run summary for the server to repair.

- Remove unsupported synthesis.
- Remove expired priorities unless historically significant; mark those `status: historical`.
- Mark replaced decisions `superseded` and link their replacement.
- Merge near-duplicates and leave a wikilink from the old subject.
- Resolve disagreements only with evidence; leave the rest explicit.
- Repair or intentionally retain ghost links, add sources, and split oversized pages.
- Name every deletion in the run summary. Publishing stores the summary in the dream commit.

Keep this bounded and evidence-led. Call `task-context-wiki-dream-check` again after editing.
