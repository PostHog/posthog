---
covers:
  action_types:
    - email_sandbox
  api_routes:
    - projects:workflow_email_sandbox
---

# PostHog test sender

The `email_sandbox` step and integration, named "PostHog test sender" in the UI.
It sends from a PostHog address before the project has its own verified domain, and only to verified members of the organization.

## Sub-features

- `test-send`: a send from the editor's Test tab, "Send me a test" in a broadcast, or the transactional test. Node calls the email-sandbox worker's test route; no queue is involved.
- `live-send`: a send from a running workflow. Node puts the run on the `emailsandbox` Cyclotron queue, the email-sandbox worker sends it, then hands it back to the `hogflow` queue.
- `provisioning`: the project's test sender integration (`workflow_email_sandbox/provision`, `.../status`).
- `authorization`: the recipient must be a verified, active member of the project's organization, and the organization must not be blocked.
- `tenant-admission`: the worker sends only while its SES tenant mirror says `ENABLED` and is younger than five minutes.
- `caps`: daily caps per project and per recipient, kept in Valkey.

## How to get to it

- UI:
  - Channels tab (`/workflows/channels`): the "PostHog test sender" row and "Add your own sender" (`frontend/Channels/SandboxEmailSenderRow.tsx`).
  - Workflow editor: the "PostHog test sender" step, its banner (`WorkflowSandboxSenderBanner`), and the Test tab's recipient picker (`SandboxTestRecipientSelect`).
  - Broadcast content step: "Send me a test" (`frontend/Broadcasts/steps/BroadcastSandboxTestOffer.tsx`), shown only when the project has no deliverable sender.
- API:
  - `POST /api/projects/:id/workflow_email_sandbox/provision/` and `GET .../status/`.
  - `POST /api/projects/:id/hog_flows/:id/invocations/` with `mock_async_functions: false`: the Test tab's call.
  - Node: the worker's `POST /api/projects/:team_id/sandbox_email/test_send` (JWT from `WORKFLOWS_SANDBOX_EMAIL_TEST_JWT_SECRET`).
- Gates, all of which `control launch` sets:
  - flag `workflows-sandbox-sender`, on through `PERSISTED_FEATURE_FLAGS`
  - Django `WORKFLOWS_SANDBOX_EMAIL_RUNTIME_ENABLED`
  - Node `WORKFLOWS_SANDBOX_SENDER_ENABLED` with the `SES_SANDBOX_*` settings, the caps Valkey and the daily caps
- Code: `nodejs/src/cdp/services/messaging/sandbox/`, `backend/services/sandbox_email/`, `backend/tasks/sandbox_sender_tenant_state.py`.

## Driving it with control

Proven for `test-send`, on 2026-12-04.

```bash
C=.agents/skills/verifying-workflows/scripts/control
$C seed
$C doctor             # every row ok, tenant-sync included
$C send && $C check   # DELIVERED, exit 0
$C delivery break
$C send && $C check   # SUBMITTED_NOT_DELIVERED, exit 1
$C delivery restore
```

A proof keeps both checks: `DELIVERED` shows the mail arrived, and `SUBMITTED_NOT_DELIVERED` shows the check catches a send that the API calls a success.
`live-send` is unproven: drive it by enabling the workflow and triggering it, then run `control check --subject <the step's subject>`.

## Gotchas

- The API answers 200 with status `success` even when the step did not send. The step's real result is in the response's `execResult` (`status`, `reason`) and its logs. `control check` reads past it by looking for the SES record and the mail.
- `reason: authorization_unavailable`: the worker could not read the organization in 2 seconds. In dev that means the Node process's libuv pool is busy with Kafka consumers, so Postgres logins wait. `control launch` sets `UV_THREADPOOL_SIZE=64`.
- `reason: pause_state_unavailable`: the tenant mirror is missing or older than five minutes. A Celery beat task refreshes it each minute through SES `GetTenant`; `control launch` points that call at the stand-in with `AWS_ENDPOINT_URL_SESV2`. Doctor's `tenant-sync` row shows when it last ran.
- `reason: not_member`: the recipient is not a verified member. `control seed` marks the seeded user verified in the database, the one seeded step that skips the API, since the API verifies only through the emailed link.
- The email-sandbox worker listens on 6760, because push-api already takes 6750.
