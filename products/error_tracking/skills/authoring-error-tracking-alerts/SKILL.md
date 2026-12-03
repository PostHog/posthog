---
name: authoring-error-tracking-alerts
metadata:
  audience: customer
description: >
  Author platform-backed or legacy Error tracking notifications. Use when the user asks to create,
  enable, or pause error alerts, notify on issue creation, reopening, or assignment, or configure legacy
  spike notifications. Covers choosing the alert system, deduplication, destinations, and verification.
---

# Authoring error tracking alerts

Choose the issue changes, scope, and destination the user needs.
Check existing alerts before creating another, and keep platform-backed configurations separate from legacy HogFunction notifications.

## When to use this skill

- The user asks to set up alerts / notifications for errors or exceptions in their project.
- The user wants a starter set of alerts after enabling error tracking.
- The user pastes an issue link and asks "notify me when this happens again" — usually `_reopened` with a
  per-issue property filter.

## When _not_ to use this skill

- Tuning the spike detector itself (multiplier, window, threshold). That lives behind the spike detection
  config endpoint and is not exposed via MCP today.
- Investigating an active incident — query the issue / its events directly via
  `posthog:query-error-tracking-issue` and `posthog:query-error-tracking-issue-events` instead of
  authoring more alerts mid-fire.
- Configuring volume-threshold alerts (count of `$exception` events over a window). That's a logs-style
  alert and is not in scope here — error tracking alerts ride the lifecycle events instead.

## Choose the alert system

Discover the `posthog:error-tracking-platform-alerts-*` tools before configuring a new alert.
Prefer them when available and the requested triggers and destinations are supported.
They require the Error tracking alert rollout and both alert and Error tracking API scopes.
If the user requests platform alerts but the tools are unavailable, explain the access requirement instead of creating a legacy notification.
Keep existing HogFunctions on the legacy tools unless the user explicitly requests a migration.

## Platform-backed alert workflow

1. Confirm which issue changes to announce: `issue_created`, `issue_reopened`, and/or `issue_assigned`.
   Do not substitute legacy event names or a spiking trigger.
   Supported destinations are Slack, Microsoft Teams, Discord, and HTTPS webhooks; editable Slack templates, email, in-app, and incident-manager destinations are not exposed here.
2. Call `posthog:error-tracking-platform-alerts-list` and follow every page.
   Check matching triggers and filters; use `posthog:error-tracking-platform-alerts-destinations-list` for their destinations.
   A redacted webhook host does not prove that two endpoints are the same. Ask the user when a possible duplicate is ambiguous.
3. Confirm the destination with the user and resolve Slack workspace/channel IDs using the integration tools below.
   Create with `posthog:error-tracking-platform-alerts-create`, supplying a name and `source_config.condition.triggers`.
   Put property filters under `source_config.filters.properties`; issue description and fingerprint filters are unsupported.
   The tool keeps grouping per issue. Do not copy the legacy `filters.events` or message-body payload.
4. Add the destination with `posthog:error-tracking-platform-alerts-destinations-create`, passing the returned configuration ID as `id`.
   If this fails, retain that ID and fix the destination; do not create another configuration.
   If the create outcome is uncertain, list and reconcile before retrying it.
5. Verify the configuration with `posthog:error-tracking-platform-alerts-retrieve` and list its destinations.
   Report enabled state, selected changes, filters, and destination label or webhook host, without credentials.
   Successful configuration is not proof that a notification was delivered.

To pause or enable an existing configuration, use `posthog:error-tracking-platform-alerts-partial-update` with its ID and `enabled: false` or `true`.
When changing `source_config`, read first and send the complete triggers and filters to retain.
Remove selected destinations with `posthog:error-tracking-platform-alerts-destinations-delete`.
Use `posthog:error-tracking-platform-alerts-delete` only after confirming permanent configuration deletion.

The remaining instructions apply to legacy HogFunction notifications.

## Legacy tools

| Tool                                           | Job                                                              | Where it fits                |
| ---------------------------------------------- | ---------------------------------------------------------------- | ---------------------------- |
| `posthog:error-tracking-alerts-list`           | List existing alerts (paginated); dedupe before creating.        | Step 2 — dedupe.             |
| `posthog:integrations-list`                    | Find the user's Slack workspace id (filter by `kind=slack`).     | Step 3 — pick channel.       |
| `posthog:integrations-channels-retrieve`       | List Slack channels for a workspace.                             | Step 3 — pick channel.       |
| `posthog:error-tracking-alerts-create`         | Create the alert (HogFunction with `type=internal_destination`). | Step 4 — ship.               |
| `posthog:error-tracking-alerts-partial-update` | Toggle, rename, or modify an existing alert.                     | When tuning, not authoring.  |
| `posthog:error-tracking-alerts-delete`         | Soft-delete an alert.                                            | When the user says "remove". |

## Legacy trigger events

There are three lifecycle events. Each has a different "noise vs urgency" trade-off — picking the wrong
one is the most common cause of alert fatigue here.

| Event                            | Fires when                                            | Use when                                                                                                                            |
| -------------------------------- | ----------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------- |
| `$error_tracking_issue_created`  | A brand-new issue first appears.                      | Small projects, or projects where every new error type is genuinely worth a look. Floods large/noisy projects.                      |
| `$error_tracking_issue_reopened` | A previously resolved issue starts emitting again.    | Catch regressions on issues someone already triaged. The safest "I want to know if this comes back" trigger.                        |
| `$error_tracking_issue_spiking`  | The spike detector flags abnormal volume on an issue. | Production projects with high baseline volume. Threshold/multiplier is shared across the project — check spike config before using. |

If the user is vague ("alert me on errors"), default to `_spiking`. It's the most signal-dense trigger
and the least likely to cause alert fatigue. Confirm explicitly before proceeding.

## Legacy workflow

### 1. Confirm intent

You need three things from the user before creating anything:

- **Which trigger event.** If unspecified, recommend `_spiking` and ask for confirmation. Do not silently
  pick one.
- **Which channel.** Slack channel name, webhook URL, Linear team, etc. Never hardcode a production
  channel. If the user says "the dev channel", ask for the exact channel id or name.
- **Which scope.** All issues (most common), or scoped to a specific issue / exception type / assignee.

### 2. Dedupe against existing alerts

Scan **every** destination before you decide. The endpoint is paginated and defaults to 100 rows per
page, so a single default call misses older alerts on a project with hundreds of destinations.

Call `posthog:error-tracking-alerts-list` with `type: ["internal_destination"]` and `limit: 1000`. If the
response still carries a non-null `next`, keep paging with `offset` until `next` is null. Then filter the
collected rows client-side by `filters.events[].id` and by any per-issue scope in `filters.properties`.

The list response carries no `inputs`, so it does not tell you which channel or URL a row delivers to.
Read the destination off `name` and `description` instead — the naming convention below puts the channel
in the name. When a row matches on event and scope but its name does not say where it delivers, do not
guess: show the user the matching names and ask whether one of them is the alert they mean.

- If an alert exists for the **same event** delivering to the **same channel** with the **same scope**,
  stop. Tell the user it already exists and ask whether they want to change anything (in which case use
  `error-tracking-alerts-partial-update`) or skip.
- Multiple alerts on the same event for the same channel produce duplicate Slack messages — the user
  almost never wants this.
- Multiple alerts on the same event for **different** channels (e.g. one for `#oncall`, one for the
  oncall webhook) is fine and sometimes intentional. Confirm.
- Multiple alerts on the same event and channel but **different scopes** (e.g. two `_reopened` alerts
  each pinned to a different `$exception_issue_id`) are not duplicates. Confirm before adding. Note that
  a scoped alert and an all-issues alert to the same channel both fire on the scoped issue.

PostHog's "alerts configured" recommendation only inspects `filters.events` — adding per-issue
`filters.properties` does not affect the status the alerts banner reports.

### 3. Pick the integration

For Slack:

1. `posthog:integrations-list` with `kind=slack` → pick the integration `id` (an integer).
2. `posthog:integrations-channels-retrieve` with that id → pick the channel id (e.g. `C0123ABC`). Channel
   names like `"#oncall"` are accepted but channel ids are preferred — they survive renames.

For webhook: the user supplies a single `https://` URL. Refuse `http://` URLs.

For Linear / GitHub / GitLab: confirm the integration is connected via `posthog:integrations-list` first,
then ask the user which project / repository / team to file issues into.

### 4. Create the alert

Call `posthog:error-tracking-alerts-create` with:

```json
{
  "type": "internal_destination",
  "template_id": "template-slack",
  "name": "<short, channel-attributed name>",
  "enabled": true,
  "filters": {
    "events": [{ "id": "$error_tracking_issue_created", "type": "events" }]
  },
  "inputs": {
    "slack_workspace": { "value": <slack_integration_id_int> },
    "channel": { "value": "<channel_id>" },
    "text": { "value": "..." },
    "blocks": { "value": [...] }
  }
}
```

The canonical Slack `blocks` payload for each event lives in
[references/block-templates.md](./references/block-templates.md). Copy the matching block verbatim — it
matches the in-product alert wizard, so agent-created alerts look identical to UI-created ones.

For per-issue scoping — `created` / `reopened` only, spiking events carry no exception properties — add
to `filters`:

```json
"properties": [
  { "key": "$exception_issue_id", "value": "<issue_uuid>", "operator": "exact", "type": "event" }
]
```

Other useful property filters: `$exception_types` (exception class names, an array), `name` (issue
title). See [references/event-triggers.md](./references/event-triggers.md) for the full property surface
per event.

### 5. Verify

Echo the alert back to the user with: name, trigger event (human-readable), destination, and a one-line
preview of the message body. Do not echo Slack workspace ids or webhook URLs — those are sensitive. Tell
the user how to disable: "you can pause this alert by setting `enabled: false` via
`error-tracking-alerts-partial-update` or by toggling it in the destinations UI."

## Naming convention

Use `<trigger> · <channel> (auto)` so the user can scan their alert list and spot agent-created entries.
Examples:

- `Issue spiking · #oncall (auto)`
- `Issue reopened · #regressions-webhook (auto)`
- `Issue created · Linear/Eng (auto)`

Do not use the issue title in the name — alerts can match many issues, and the title becomes stale once
the issue evolves.

## Token-economy rules

- One complete `posthog:error-tracking-alerts-list` scan up front, not per candidate. The scan is
  complete only when `next` is null — page through it once and reuse the collected rows for every
  candidate.
- Reuse a single integration lookup for multiple alerts going to the same workspace.
- Confirm the channel / URL with the user **before** creating each alert. Never batch-create alerts to a
  destination the user has not explicitly named.
- Cap iteration at 1 round per alert. If the user wants three alerts, that's three create calls — not
  three create calls per alert.

## Output

Report what you did, in this shape:

- For each shipped alert: name, trigger event, destination (channel name or webhook host — never the
  full URL), enabled state.
- For each skipped alert: trigger + channel + why (already exists, user declined, missing integration).
- Anything the user should do next: enable the spike detection config (if they picked `_spiking` and the
  detector hasn't been turned on), wire up source maps (so the alert's stack trace links resolve), or
  tune the alert filters after watching it for a day.

## Related skills

- **`triaging-error-issues`** — work out which issues actually matter before wiring alerts for them
- **`investigating-error-issue`** — deep-dive an issue an alert fired for
- **`authoring-log-alerts`** — the same alerting job, but for log lines instead of exceptions
