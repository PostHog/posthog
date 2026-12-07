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
- Gates:
  - flag `workflows-sandbox-sender`, on through `PERSISTED_FEATURE_FLAGS`
  - Django `WORKFLOWS_SANDBOX_EMAIL_RUNTIME_ENABLED`
  - Node `WORKFLOWS_SANDBOX_SENDER_ENABLED` with the `SES_SANDBOX_*` settings, the caps Valkey and the daily caps
- Code: `nodejs/src/cdp/services/messaging/sandbox/`, `backend/services/sandbox_email/`, `backend/tasks/sandbox_sender_tenant_state.py`.

## Driving it

Unproven on a plain dev stack. Dev has no SES, and no hogli intent starts the email-sandbox worker, so the step skips or fails.
The control CLI in [#149363](https://github.com/PostHog/posthog/pull/149363) adds both, and proves `test-send` end to end: a mail that arrives, and a lost one that its check catches.

## Gotchas

- The API answers 200 with status `success` even when the step did not send. The step's real result is in the response's `execResult` (`status`, `reason`) and its logs. Look for the mail, not the API status.
- `reason: authorization_unavailable`: the worker could not read the organization in 2 seconds. In dev that means the Node process's libuv pool is busy with Kafka consumers, so Postgres logins wait. Start Node with `UV_THREADPOOL_SIZE=64`.
- `reason: pause_state_unavailable`: the tenant mirror is missing or older than five minutes. A Celery beat task refreshes it each minute through SES `GetTenant`. Without SES the call fails, so a plain dev stack has no mirror.
- `reason: not_member`: the recipient is not a verified member. The API verifies a member only through the emailed link, so a local proof marks its recipient verified in the database.
- The email-sandbox worker listens on 6760, because push-api already takes 6750.
