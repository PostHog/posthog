---
name: setting-up-conversion-goals
metadata:
  audience: customer
description: >
  Sets up a conversion goal for web analytics and marketing analytics: picks the outcome (signup, purchase, demo
  request, subscription, download), backs it with exactly one custom event or one action, measures it with the
  conversionGoal input of query-web-overview and query-web-stats, pins the action for the web analytics Goals tile,
  and adds it as a marketing analytics conversion goal when those tools are available. Use when the user asks to
  "set up a conversion goal", "track conversions", "add a goal to web analytics", "what's my conversion rate",
  "which channels convert", "define a key event", or "configure conversion goals for marketing analytics", or when
  setting up web analytics end to end. Says exactly what the user has to click when no tool can save the goal.
---

# Setting up conversion goals

A conversion goal is the one outcome a website drives toward, like a signup, a purchase, or a demo request.
Google Ads calls these conversion actions, and GA4 calls them key events.
In PostHog, each goal is backed by **one** custom event or **one** action, never a mix.
Docs to link: [Conversion goals](https://posthog.com/docs/web-analytics/conversion-goals), [Web analytics dashboard goals](https://posthog.com/docs/web-analytics/dashboard#goals), [Marketing analytics conversion goals](https://posthog.com/docs/web-analytics/marketing-analytics#conversion-goals).

## Where a goal lives

A goal shows up in three places, and each is stored differently:

| Place                                                                               | Stored as                                                                 | How an agent sets it                                                                                         |
| ----------------------------------------------------------------------------------- | ------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------ |
| Web analytics conversion metrics (conversions, unique conversions, conversion rate) | Not saved. A filter on the dashboard view, kept in its URL.               | Pass `conversionGoal` to `posthog:query-web-overview` / `posthog:query-web-stats`, and give the user a link. |
| Web analytics **Goals** tile                                                        | Up to five actions, pinned ones first, then the most recently calculated. | Pin the action with `posthog:action-update` (`pinned_at`), if a slot is free.                                |
| Marketing analytics conversion goals                                                | Saved in the project's marketing analytics settings.                      | `posthog:marketing-analytics-create-conversion-goal`, if the tool is available.                              |

There is no saved default conversion goal for the web analytics dashboard yet.
Do not tell the user the goal is "saved" on the dashboard: it is a link that opens the dashboard with the goal applied.

## Workflow

### 1. Pick the goal

Ask what counts as a conversion for this site if the user has not said.
If they want a suggestion, look at the project's events and actions and propose the most likely one, in this order: completed purchase, signup, demo or contact request, subscription, download.
Pick one goal per run unless the user asks for more.
Say which one you picked and why.

### 2. Back it with one event or one action

- **A clean custom event exists** (`user_signed_up`, `order_completed`): use it as is.
  Check its 30-day volume first with `posthog:read-data-schema` or a count query.
  Also check that it carries `$session_id` (see "Check session coverage" below).
- **The outcome is spread across events, or only exists as a pageview or a click**: create one action with the `creating-actions-from-events` skill, then use that action.
- **The outcome is not tracked at all**: stop and tell the user.
  Recommend capturing a custom event at the moment of success (server-side when possible), and link [Capturing custom events](https://posthog.com/docs/getting-started/send-events).
  A goal on an event with no data shows zero conversions.

Before creating an action, call `posthog:actions-get-all` with `search` to reuse an existing one.

Prefer the completed outcome over intent: a "Sign up" button click is not a signup.
If autocapture is the only option, say that it can break when the page changes.

#### Check session coverage

Web analytics only counts conversions on events that carry a valid `$session_id`.
Browser events from posthog-js have one.
Events sent from a backend SDK usually do not, so a server-side `order_completed` can have real volume and still show zero web analytics conversions.
Check the share before you pick an event:

```sql
SELECT count() AS events, countIf(notEmpty(properties.$session_id)) AS with_session
FROM events
WHERE event = 'order_completed'
  AND timestamp > now() - INTERVAL 30 DAY
```

If most events have no session ID, tell the user before going on.
The fix is to pass the browser session ID to the backend (`posthog.get_session_id()`, or the `tracing_headers` option of `posthog.init`) and send it as `$session_id` on the server event.
Link [Server SDKs and sessions](https://posthog.com/docs/data/sessions#server-sdks-and-sessions).
Until then, back the goal with a browser-side event or action (such as the success pageview) if one exists.

### 3. Measure it in web analytics

Run `posthog:query-web-overview` over the last 7 or 30 days with the goal:

```json
{
  "kind": "WebOverviewQuery",
  "dateRange": { "date_from": "-30d" },
  "conversionGoal": { "actionId": 123 }
}
```

For a custom event use `{ "customEventName": "user_signed_up" }` instead.
The response adds total conversions, unique conversions, and conversion rate.
To see which channels convert, run `posthog:query-web-stats` with `"breakdownBy": "InitialChannelType"` and the same `conversionGoal`.

If conversions are zero while the event has volume, check session coverage first, then that `filterTestAccounts` is not dropping all of it and that the date range covers the data.

### 4. Make it show up on the dashboard

- **Goals tile**: the tile shows the five oldest pins, then unpinned actions.
  A new pin goes after every existing pin.
  List pinned actions first with `posthog:actions-get-all` (`ordering: "pinned_at"`, `limit: 10`) and count those with a `pinned_at`.
  With fewer than five, set `pinned_at` to the current time with `posthog:action-update`.
  With five or more, the new pin will not show: ask the user which pinned action to unpin (set its `pinned_at` to `null`), and never pick one yourself.
- **Conversion metrics**: give the user a link to the web analytics dashboard with the goal applied.
  Get the dashboard URL with `posthog:generate-app-url` (`url: "/web"`), which carries the project's own host and region.
  Append `?conversionGoal.actionId=<id>` or `?conversionGoal.customEventName=<url-encoded event>` to it.
  Never write the host by hand.
  To apply it by hand, the user opens **Web analytics**, clicks **Add conversion goal** next to the filters, and picks the event or action.
  Tell the user to bookmark the link, because the dashboard does not remember the goal.

### 5. Add it to marketing analytics (when the tools exist)

If `posthog:marketing-analytics-conversion-goals` is available, call it first to see existing goals, since names must be unique.
Then call `posthog:marketing-analytics-create-conversion-goal`, following that tool's description for the `goal` object.
For an event, send `kind: "EventsNode"` with `event`; for an action, `kind: "ActionsNode"` with `id`.
Set `counts_as_customer` when converting means becoming a customer, and `counts_as_revenue` with `math: "sum"` and `math_property` when the event carries money.
Confirm with `posthog:marketing-analytics-explain-conversion-goal` that conversions carry UTM sources.

If those tools are not available, tell the user to add it by hand: open **Settings** > **Marketing analytics** (`/settings/environment-marketing-analytics`), go to **Conversion goals**, pick the event or action, and give it the same name.

## Report back

- The goal, and the event or action behind it (with its link).
- The 30-day conversions and conversion rate, and the top converting channel if you ran the breakdown.
- Where it now appears: the Goals tile if pinned, the dashboard link for conversion metrics, marketing analytics if added.
- What the user still has to do by hand, stated as clicks.

## Guardrails

- One goal, one event or action. To combine several events, make one action, not several goals.
- Do not unpin, rename, or delete actions other dashboards or goals may use without asking.
- Do not change or delete existing marketing analytics goals without asking: their reports change with them.
- For multi-step analysis (pricing page to signup to purchase) suggest a [funnel](https://posthog.com/docs/product-analytics/funnels) instead of more goals.
