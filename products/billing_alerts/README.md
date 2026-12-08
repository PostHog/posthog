# Billing alerts

Billing alerts are organization-wide spend alerts on the organization's PostHog bill.
Each one is a row on the shared alerts platform (`PlatformAlertConfiguration`, source kind `billing`).
Billing keeps no row of its own for an alert.

The row has a home team, the project that runs its checks and holds its destinations and history.
Callers address an alert by organization, through the platform's organization facade.
Only organization Admins and Owners can read or write them, and the API is gated by the `billing-alerts` flag on the server.

`logic/platform_alerts.py` is billing's write and read path: create, list, get, update, mute, delete, destinations, history and check-now.
The platform fixes the settings billing does not expose: one instance, cooldown 0, and an hourly check from the native lifecycle in `platform_source_config.py`.
Destinations are `AlertDestination` rows for Slack, Microsoft Teams and webhooks.
A Slack destination must use a Slack workspace connected to the home project.

`platform_source_cycle.py` evaluates due alerts: one billing call per batch, comparing the current-period or projected total, after discount, with the threshold in USD.
A firing or a resolve goes to the alert's destinations through the platform's native delivery.
`platform_wording.py` words the message: the amount and the threshold in USD with cents, and a link to the billing Alerts tab.
Check-now runs the same comparison without recording or sending anything.

The legacy `BillingAlertConfiguration` stack (its models, Temporal schedule, HogFunction destinations and events) is still in the tree, unused by the API, until it is deleted.

The MCP server has create and partial-update tool definitions for billing alerts, switched off until billing alerts are ready for general use.

The Billing tab uses the shared alert editor, destination editor, next-check status, and history chart from `products/alerts`.
Billing supplies its own form, threshold labels, value formatting, API calls, and destination payloads.
