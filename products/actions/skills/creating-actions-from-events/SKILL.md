---
name: creating-actions-from-events
metadata:
  audience: customer
description: >
  Turns a project's raw events into named PostHog actions: finds candidate custom events, autocaptured clicks and
  form submits, and pageview URLs, checks for existing actions, proposes clear names, creates the actions with
  action-create, and verifies each one matches the events it should. Use when the user asks to "create actions",
  "define key events", "track signups / purchases / demo requests from my events", "group these events into one",
  "rename an event", "turn this click into an action", "make an action for visits to /pricing", or needs an action
  to back a conversion goal, funnel step, or web analytics goal. For finding a CSS selector in autocapture data, it
  hands off to exploring-autocapture-events.
---

# Creating actions from events

An action is a named, retroactive definition over events.
Each action has one or more steps, and the steps are OR-ed.
A step matches a custom event, an `$autocapture` click or submit, a `$pageview` URL, or a `$screen` name, optionally narrowed by property filters.
Insights, funnels, web analytics goals and marketing analytics goals can all use an action in place of an event.

Docs to link when you explain an action to the user: [Actions](https://posthog.com/docs/data/actions), [Autocapture](https://posthog.com/docs/product-analytics/autocapture), [Capturing custom events](https://posthog.com/docs/getting-started/send-events).

## When an action is the right tool

- The thing to measure is spread over several events (three signup buttons, two checkout paths) and needs one name.
- The thing to measure only exists as autocapture or a pageview, so there is no custom event to point at.
- A custom event has a cryptic name, and the user wants a readable one in reports.

If the project already sends one clean custom event for the outcome (for example `user_signed_up`), an action is optional.
Point the goal or insight at the event directly, unless the user wants it named or pinned as an action.
If the outcome is not tracked at all, say so: an action cannot match events that were never captured.
Suggest capturing a custom event, since autocapture breaks when the UI changes.

## Workflow

### 1. Learn what the user wants to measure

Turn the request into a short list of outcomes, such as "signed up", "started checkout", or "requested a demo".
If the user asked for "actions for my key events" without naming them, propose the usual ones for the product type (signup, activation, purchase, demo request, contact form) and confirm the list before creating anything.

### 2. Check what already exists

Call `posthog:actions-get-all` with `search` for each outcome (for example `search: "sign"`), and a `limit`.
Projects can hold thousands of actions, so never list them all.
If an action already covers the outcome, reuse it.
Read it with `posthog:action-get` and tell the user what it matches, rather than creating a near-duplicate.

### 3. Find the events behind each outcome

Look at real data from the last 30 days before you write a step.

- **Custom events**: use `posthog:read-data-schema` to list events and search names (`signup`, `sign_up`, `purchase`, `order`, `checkout`, `demo`, `contact`, `subscribe`).
  Check volume with a count over the last 30 days.
- **Pageviews**: when the outcome is reaching a page (a thank-you page, `/welcome`, `/checkout/success`), find the URLs with a query such as:

  ```sql
  SELECT properties.$pathname AS path, count() AS views
  FROM events
  WHERE event = '$pageview'
    AND timestamp > now() - INTERVAL 30 DAY
    AND properties.$pathname ILIKE '%thank%'
  GROUP BY path
  ORDER BY views DESC
  LIMIT 20
  ```

- **Autocapture**: when the outcome is a click or a form submit, follow the `exploring-autocapture-events` skill to find a stable selector (prefer `data-attr`) and check it is unique.
  Come back here with the selector, text, and URL that identify the element.

Prefer, in order: a custom event, a thank-you or success pageview, then an autocapture selector.
A click on "Sign up" is intent, not a completed signup, so say which one the action measures.

### 4. Propose the actions

Show the user a short table before you create anything: name, steps, and 30-day count of the matching events.
Name actions after the outcome, in plain words a stakeholder would use: `Signed up`, `Requested demo`, `Purchase completed`.
Do not put the event type or selector in the name.
Put the details in `description`.

### 5. Create each action

Call `posthog:action-create` once per action.
Add only the filters needed to match the right events, since every extra filter breaks more easily when the site changes.

```json
{
  "name": "Requested demo",
  "description": "Demo form submitted on /demo, or the demo_requested event from the backend.",
  "steps": [
    { "event": "demo_requested" },
    {
      "event": "$autocapture",
      "selector": "form[data-attr='demo-form']",
      "url": "/demo",
      "url_matching": "contains",
      "properties": [{ "key": "$event_type", "value": "submit", "operator": "exact", "type": "event" }]
    }
  ]
}
```

Step fields:

- `event`: `$pageview`, `$screen`, `$autocapture`, or a custom event name.
- `url` + `url_matching` (`exact`, `contains`, `regex`): the page URL. For `$pageview` steps this is the page itself.
- `selector`, `tag_name`, `text` + `text_matching`, `href` + `href_matching`: autocapture element filters.
- `properties`: event or person property filters, each with `key`, `value`, `operator`, and `type` (`event` or `person`).

A selector matches the element or any of its ancestors, so a `form` selector also matches clicks and input changes inside the form.
For a form, filter on `$event_type` = `submit`; for a button or link, on `click`.

Pageview step example: `{ "event": "$pageview", "url": "/checkout/success", "url_matching": "contains" }`.
Watch out for `contains`: `/signup` also matches `/signup/sso-error`.
Use `regex` with an anchor (`/signup/?$`) when that matters.

Set `pinned_at` only when the user wants the action on the web analytics Goals tile.
That tile shows the five oldest pins first, so a new pin only shows when fewer than five actions are pinned.
The `setting-up-conversion-goals` skill covers the check.

### 6. Verify

Actions are retroactive, so check them against past data right away:

```sql
SELECT count() AS matches, uniq(person_id) AS people
FROM events
WHERE matchesAction('Requested demo')
  AND timestamp > now() - INTERVAL 30 DAY
```

Compare the count with what you saw in step 3.
Zero matches usually means a URL that did not match exactly or a selector with a typo.
Read the action back with `posthog:action-get`: a non-null `selector_warning` on a step means the selector can never match.
Fix the step with `posthog:action-update`.
A count far above what you expected means a step is too broad, so sample a few matching events and tighten it.

## Report back

For each action, give its name, what it matches, the 30-day count, and its link.
Mention what to use it for next: a funnel, a trend, or a conversion goal (see the `setting-up-conversion-goals` skill).
If an outcome is only matched by autocapture, recommend a custom event for it.

## Guardrails

- Never delete or rewrite an existing action without asking: insights, cohorts and goals may depend on it.
- Action names must be unique in the project.
  If `action-create` rejects a name, look for the existing action instead of adding a suffix.
- Autocapture only exists for web projects using posthog-js with autocapture on.
  For mobile, use `$screen` steps or custom events.
