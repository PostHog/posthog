---
covers:
  api_routes:
    - projects:hog_flows
    - projects:workflow_sending_rules
  webhooks:
    - ses-events
  scenes:
    - Workflows
---

# Deliverability: reputation and sending rules

The user checks sending health and sets limits.

## Sub-features

- `reputation-tab`: Healthy, Warning, Critical, Suspended, and the "By mailbox provider" table.
- `sending-paused-banner`: resume sending.
- `suspension-banner`.
- `sending-tier`.
- `settings`: engagement events, UTM tags on links, email clicks linked to sessions, tracking consent, frequency cap, AI task limits, Replay Vision scan limits.

## How to get to it

- UI: `/workflows/reputation` and `/workflows/settings` (`frontend/Workflows/Reputation/WorkflowsReputation.tsx`, the `environment-workflows` section in `frontend/src/scenes/settings/`).
- API: `hog_flows/reputation`, `email_sending_suspension`, `resume_email_sending`, `workflow_sending_rules`.
- MCP: `workflows-reputation-get`, `workflows-sending-rules-get`, `workflows-sending-rules-update`.

## Driving it with control

Unproven.

## Gotchas

- Reputation comes from SES tenant events, so a local stack shows no data.
