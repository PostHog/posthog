---
covers:
  api_routes:
    - projects:hog_flows
    - projects:workflow_email_log
  scenes:
    - Workflow
---

# Monitoring

After enabling a workflow, the user watches its runs.

## Sub-features

- `overview`: shown for active workflows only.
- `invocations`: run list and run detail.
- `metrics`: "Whole workflow" and "Per step", plus Email and Push summaries.
- `logs`.
- `history`: revisions and restore.
- `assets`.
- `self-driving`: suggestions, when any exist.

## How to get to it

- UI: the tabs of `/workflows/:id/:tab` (`frontend/Workflows/WorkflowScene.tsx`, `WorkflowMetrics.tsx`, `WorkflowInvocations.tsx`).
- API: `hog_flows/:id/` `logs`, `metrics`, `metrics/global`, `metrics/version`, `invocation_results`, `in_flight`, `revisions`, `assets`.
- MCP: `workflows-stats`, `workflows-global-stats`, `workflows-logs`, `workflows-list-invocations`, `workflows-get-invocation`, `workflows-list-revisions`, `workflows-restore-revision`.
- Flag: `workflows-email-activity` (email viewer).

## Driving it with control

Unproven.

## Gotchas

- Metrics come from ClickHouse app metrics, so they lag the run by the ingestion delay.
