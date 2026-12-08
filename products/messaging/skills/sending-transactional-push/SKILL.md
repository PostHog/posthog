---
name: sending-transactional-push
metadata:
  audience: customer
  feature_flag: workflows-transactional-push-api
description: >-
  Set up PostHog transactional push notifications: one-off pushes that code sends to one person, such as order
  updates, sign-in alerts, new messages and reminders a person's action triggers. Use whenever the user wants to send
  a push notification from their backend, moves one from another provider (OneSignal, Firebase Cloud Messaging
  directly, Expo, Customer.io, Braze), or debugs one. Covers the push channel, the template, making it sendable from
  code, the API key, sending with the API, idempotency keys, and checking that a send arrived.
---

# Sending transactional push notifications

A transactional push is a one-off notification that a person's action triggers, such as an order update.
In PostHog, the user writes the notification as a push template, makes it sendable from code, and their backend sends it to one person with one API call.
The notification goes only to the devices that person registered with identity verification for the template's apps.
Push setup is at https://posthog.com/docs/workflows/push-notifications.md.

## Check that the project can use it

Look for the `workflows-create-push-template` and `workflows-make-push-template-transactional-prepare` tools before you promise anything. No tool sends a push: the user's backend does, or a person with the Send test form on the push's page.

- If they are missing, transactional push is not on for the project yet, or the MCP connection lacks the scopes. Tell the user which one applies if you can tell, otherwise say both.
- Don't work around a missing tool with other tools.

## Set it up

1. Find the project's push channels: integrations of kind `firebase` (Android, and iOS through Firebase) and `apns` (iOS directly). If there are none, point the user to the push setup docs to add one first. PostHog drops device registrations for an app that has no channel yet, so devices registered before the channel exists must register again.
2. Turn on Identity verification on each of those channels, and have the app register each device with an identity token that the user's backend signs (ES256) for the logged-in person. A transactional push goes only to devices registered this way, so a device registered without a token gets nothing. The app must also unregister the device when the person logs out, so the next person on that phone doesn't get the previous one's notifications.
3. Create the template with `workflows-create-push-template`: `content.push` has a `title`, a `body` and the `channels` to send through. Use `{{ variables.name }}` for each value a send passes. Add `link` for where a tap goes and `data` for string values the app's code reads. The template can't read person properties.
4. Make it sendable with the `workflows-make-push-template-transactional` pair. The user must confirm, and it can't be undone. Transactional sends skip marketing opt-outs and frequency caps, so never do this for marketing.
5. The user creates a project secret API key with the Transactional messages scope set to Write. Never ask them to paste the key into the chat.
6. Their backend sends with `POST /api/projects/{project_id}/messaging/send/push/` and a JSON body of `template_id`, `distinct_id` and `message_data`. Show them the call in their language. Take `distinct_id` from the person the backend has authenticated for that action, never from an ID the client sends, since the key can notify anyone in the project. Add an `Idempotency-Key` header, such as `order-shipped-<order id>`, so a retry within 24 hours doesn't send twice.

## Check a send

- A 202 means queued. The `message_id` in the response finds the run in the template's Sends tab.
- A person with no verified device for the template's apps gets nothing. The send still returns 202 and shows as skipped in Metrics. Check that the app registers the device with an identity token, under the same distinct ID the backend sends to.
- A device that uninstalled the app is removed after the first failed delivery.
- `transactional_push_paused` has three causes, and the error message says which:
  - The template's workflow was turned off. Ask the user before you turn it back on.
  - The workflow was deleted. Making the template sendable again creates a new one, which needs the user's confirmation.
  - The workflow's push step was edited outside the template. Saving the template again restores it.

## Don't decide alone

- Making a template sendable needs the user's confirmation.
- Don't send a push for the user, with another tool or with a key you find.
