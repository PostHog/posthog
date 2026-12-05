---
covers:
  channels:
    - slack
    - twilio
    - firebase
    - apns
  api_routes:
    - projects:push_token_imports
  scenes:
    - Workflows
---

# SMS, push and Slack channels

The user connects Twilio, Firebase Cloud Messaging, Apple Push Notifications and Slack, and imports push tokens.

## Sub-features

- `channel-catalog`: cards for Email, Slack, Twilio, Firebase Cloud Messaging and Apple Push Notifications, with status tags Active, Verify domain, Needs attention, Not set up.
- `new-channel-menu`.
- `push-token-import`: "Import devices".
- `your-connections`.

## How to get to it

- UI: `/workflows/channels` (`frontend/Channels/MessageChannels.tsx`, `ChannelCatalog.tsx`, `TwilioSetup/`, `FCMSetup/`, `APNSSetup/`, `PushTokenImport/`).
- API: `integrations` and `push_token_imports`.
- Flag: `workflows-push-notifications`; without it Firebase and Apple Push are hidden.

## Driving it with control

Unproven.

## Gotchas

- Slack connects through OAuth on slack.com, and Twilio needs real credentials, so neither completes on a local stack.
