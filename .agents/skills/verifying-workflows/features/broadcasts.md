---
covers:
  api_routes:
    - projects:hog_flows
    - projects:broadcast_audience_suggestions
    - projects:workflow_people_imports
  scenes:
    - Broadcasts
    - Broadcast
---

# Broadcasts

The user sends a one-time, scheduled or recurring message to an audience, through a five-step wizard: Recipients, Goal, Content, Schedule, Review.

## Sub-features

- `broadcast-list`: status filter All, Draft, Scheduled, Sending, Sent, Partly failed, Failed, Archived.
- `wizard`: "Continue", "Back", and "Send now", "Schedule broadcast" or "Send when calculated".
- `channel`: Email or Push.
- `audience`: cohorts, CSV, person properties.
- `schedule-modes`: Send now, Send later, Recurring.
- `test-send`: "Send test email", "Send another test email", "Send test notification".
- `sandbox-test`: "Send me a test" through the PostHog test sender.
- `sent-view`: Sent, Delivered, Opened, Clicked, Converted.
- `actions-menu`: "Open in workflow editor", "Archive".

## How to get to it

- UI: `/broadcasts`, `/broadcasts/new`, `/broadcasts/:id`, and the shared tabs under `/broadcasts/` (`frontend/Broadcasts/BroadcastsScene.tsx`, `BroadcastWizard.tsx`, `broadcastWizardLogic.ts`).
- API: a broadcast is a `hog_flows` row with `origin_product=broadcasts` and a batch trigger; also `broadcast_audience_suggestions` and `hog_flows/:id/convert_to_broadcast`.
- MCP: `broadcasts-create`, `workflows-convert-to-broadcast`.
- Flags: `broadcasts-ai-first-new`, `workflows-cohort-conditions`, `workflows-push-notifications`.

## Gotchas

- A real send needs the `hogflow` worker and an email sender. The default dev setup has no working SES, so there only the test sender or a maildev sender can send (see [email-channel-setup.md](email-channel-setup.md)). A stack with real SES credentials sends a broadcast to its real audience.
- "Send me a test" shows only when the project has no deliverable sender of its own.
