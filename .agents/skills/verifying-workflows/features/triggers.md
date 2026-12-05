---
covers:
  trigger_types:
    - event
    - webhook
    - manual
    - tracking_pixel
    - schedule
    - api
    - cohort
    - data-warehouse-table
    - internal-event
    - data-warehouse-view
---

# Triggers

The user picks what starts a workflow in the trigger step ("Trigger type").

## Sub-features

- `event-trigger`: "Add trigger event", with property filters.
- `webhook-trigger`: the copyable "Webhook URL".
- `manual-trigger`: run on demand.
- `schedule-trigger`: the "Repeat" picker.
- `tracking-pixel`.
- `batch-trigger`: see [batch-and-manual-runs.md](batch-and-manual-runs.md).
- `registry-triggers`: cohort membership, data warehouse rows, ticket events, survey responses, GitHub, Slack, and account changes.
- `volume-estimate`: the expected run count.

## How to get to it

- UI: the trigger step in `/workflows/:id/workflow` (`frontend/Workflows/hogflows/steps/StepTrigger.tsx`, `frontend/Workflows/hogflows/registry/triggers/`).
- Schema types: `event`, `webhook`, `manual`, `tracking_pixel`, `schedule`, `api`, `cohort`, `batch`, `data-warehouse-table`, `internal-event`, `data-warehouse-view` (`nodejs/src/cdp/schema/hogflow.ts`).
- Public Node routes: `POST` and `GET /public/webhooks/:id`, `GET /public/m/pixel` (`nodejs/src/cdp/cdp-api.ts`).
- Flags: `workflows-cohort-conditions`, `cdp-dwh-table-source`, `cdp-dwh-view-source`.

## Gotchas

- Event, webhook and schedule runs need the CDP API and the `cdp_workflows` Node group, which the `workflows` intent starts.
- The cohort trigger needs the `realtime_cohorts` Node group, which the `workflows` intent does not start.
- Schedules call Django from Node at `127.0.0.1:8000`; on a devbox where Django binds another address, Node logs `HogFlowScheduleService: failed to call Django endpoint`.
- A manual trigger needs `template_id: "template-source-webhook"` and the `event` and `distinct_id` inputs.
