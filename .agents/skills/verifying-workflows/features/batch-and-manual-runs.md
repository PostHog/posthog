---
covers:
  trigger_types:
    - batch
  api_routes:
    - projects:hog_flows
---

# Batch and manual runs

The user runs a workflow once for an audience (batch), or on demand (manual and run now).

## Sub-features

- `batch-audience`: persons or accounts.
- `blast-radius`: how many people a run reaches.
- `batch-run-log`: the Invocations tab and the "Stop run" dialog.
- `manual-run`: "Run workflow" and "Configure variables".
- `run-now`.

## How to get to it

- UI: the workflow's Invocations tab (`frontend/Workflows/WorkflowBatchInvocations.tsx`) and the batch trigger (`frontend/Workflows/hogflows/steps/batchTriggerLogic.ts`).
- API: `hog_flows/:id/batch_jobs`, `batch_jobs/:id/cancel`, `hog_flows/:id/run`, `user_blast_radius`.
- Node: `/api/projects/:team_id/hog_flows/:id/manual_invocations` and `.../batch_invocations` (`nodejs/src/cdp/cdp-api.ts`).
- MCP: `workflows-list-batch-jobs`.

## Driving it with control

Unproven.

## Gotchas

- `run` needs an active workflow.
- Manual runs need `WORKFLOWS_CANCEL_JWT_SECRET` on Django and Node. Locally both fall back to a dev key, so no setting is needed. Django answers 503 only when its key resolves empty, which needs a non-dev setting. An empty value in the environment turns off Node's fallback but not Django's, so Node rejects Django's signed call.
