# Test runs

The user opens the editor's Test tab, picks a person and clicks "Run test". For an email step, the panel offers "Confirm email test" and "Send email", then shows "Test results" and "Go to next step".

## Sub-features

- `test-invocation`: one step at a time; async functions are mocked unless the request sets `mock_async_functions: false`.
- `person-picker`: "Search by name, email, or distinct ID".
- `email-test-recipient`: the recipient override for an email step.
- `sandbox-test-recipient`: the test sender's picker, limited to organization members.
- `step-by-step`: `nextActionId` moves to the next step.

## How to get to it

- UI: Test tab in `/workflows/:id/workflow` (`frontend/Workflows/hogflows/panel/testing/HogFlowEditorPanelTest.tsx`, `HogFlowEditorNotificationPanelTest.tsx`).
- API: `POST /api/projects/:id/hog_flows/:id/invocations/`, which Django forwards to the Node CDP API.
- MCP: `workflows-test-run`.

## Driving it with control

Proven only for a test sender step: `control send` makes the Test tab's call with `mock_async_functions: false` (see [test-sender.md](test-sender.md)).
Other step types are unproven; reuse `cmd_send`'s payload with another `current_action_id`.
The Test tab sends `mock_async_functions: true` by default, so HTTP steps send nothing. Keep the mocks on for other step types, and turn them off only against a sink you own, such as the local webhook tester, with a synthetic event and person.

## Gotchas

- The response's top-level `status` is `success` whenever the run went through; the step's outcome is in `execResult` and `logs`.
- A real, unmocked send writes an audit row.
