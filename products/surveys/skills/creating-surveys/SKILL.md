---
name: creating-surveys
metadata:
  audience: customer
description: >
  Creates and launches PostHog surveys through MCP, including NPS/CSAT popovers,
  hosted feedback forms, and headless surveys. Guides survey type selection,
  audience targeting, draft review, and launch readiness. Use when asked to
  create a survey or form, or before calling survey-create. For investigating
  an existing survey's delivery or responses, use debugging-surveys instead.
---

# Creating surveys

Create a useful draft from the user's goal, then verify its audience and delivery
before launch. The workflow can run through MCP without opening the survey editor.

## Choose the delivery and questions

Infer the name, purpose, and questions from the request. Ask only for missing
information that changes who receives the survey or how it is delivered.

| User's goal                             | Survey type       | Delivery requirement                                 |
| --------------------------------------- | ----------------- | ---------------------------------------------------- |
| Feedback inside an app                  | `popover`         | A supported PostHog SDK with surveys enabled         |
| Always-available feedback button        | `widget`          | SDK support and a widget configuration               |
| A shareable hosted form                 | `external_survey` | A hosted survey link; no in-app targeting            |
| A custom form built in application code | `api`             | The app renders questions and captures survey events |

Inspect the current tool schema for question types, scales, branching,
and translations instead of guessing their JSON shapes. Minimal starting points
are in [examples](references/examples.md).

### Design for responses

These choices go with higher response rates in in-app surveys. Apply the
question advice by default. Recommend the trigger and audience advice, and ask
before adding a trigger or audience the user did not request, since both change
who receives the survey. The evidence and its limits are in
[response rates](references/response-rates.md).

- **Trigger on the moment you are asking about.** Recommend showing the survey
  after the event that marks it, such as a completed checkout or a used feature,
  through `conditions.events`. Event-triggered surveys get about twice the
  responses of page-based ones. A URL condition alone does about as well as
  showing the survey on every page. Confirm the event exists in the project
  before using it.
- **Make the first question one click.** Start with a single choice or a short
  rating. Surveys that open with an open-text question get about a fifth of the
  responses. Ask "why" in an optional open question after it.
- **Keep it short.** About 4 in 10 people who start a two- or three-question
  survey stop before the end. Prefer one to three questions unless the user
  requests more.
- **Turn partial responses on** with `enable_partial_responses: true`, so the
  first answer is kept when someone stops. It defaults to off when a survey is
  created through the API.
- **Recommend a targeted audience.** Surveys shown to a person or cohort
  audience get more responses than surveys shown to everyone.
- **Keep any popup delay under 15 seconds.** Longer delays go with fewer
  responses.

Survey names, questions, and appearance text are public content. Do not copy
private customer details into them without making that visibility clear first.

## Verify the audience and appearance

- Use `conditions` for URL, event, device, and linked-flag-variant conditions.
  Resolve existing event and flag identifiers before using them. A URL condition
  does not define a person or cohort audience.
- Use `targeting_flag_filters.groups[].properties[]` for person, group, or cohort
  targeting. Groups are alternative rules; properties within a group must all
  match. Preserve the intended audience when translating the request.
- A survey can target a cohort once `realtime.state` is `ready` for every cohort with event criteria among the cohorts it targets and the cohorts those include.
  That needs the project to have joined the realtime cohorts beta.
  A static cohort can always be targeted, and the cohorts it includes aren't checked.
  A cohort that matches only on person properties is refused too while a cohort it includes has event criteria and isn't ready.
  Before saving, read each targeted cohort with `posthog:cohorts-retrieve`, and each cohort it includes that has event criteria.
  `posthog:cohorts-set-realtime` explains each state.
  If a cohort is `off`, turn realtime on with `posthog:cohorts-set-realtime`.
  If that call is refused, tell the user what the error says.
  If it is `building` or `rebuilding`, tell the user that preparing a cohort usually takes under 30 minutes.
  Save again once it is `ready`, and don't poll in a tight loop.
  If it is `needs_attention`, nothing is preparing it: when `realtime.reason` is null, send `enabled: true` again with `posthog:cohorts-set-realtime`, and otherwise, or when that call fails, tell the user.
  A save in that state is refused as not ready yet.
  If the save is refused, the error names the cohort that isn't ready, which can be an included one.
  When it isn't a cohort you target, find it with the `search` param of `posthog:cohorts-list`, then read it with `posthog:cohorts-retrieve` and handle its state as above.
- If `realtime` is null on a cohort with event criteria, read `realtime_cohorts.access` with `posthog:project-get`.
  `off` means the project hasn't joined the realtime cohorts beta, or this user can't see realtime cohorts yet: tell the user that a project member can join the beta from the Cohorts page in PostHog.
  `serving` means the state is unavailable for the moment: read the cohort again later.
- When the cohort can't be realtime (`realtime.state` is `daily`), turning realtime on is refused, or the project doesn't join the beta, explain the restriction and offer a static snapshot or another equivalent audience definition.
  A snapshot does not update with the original cohort.
  Get agreement before making that tradeoff; never drop a rule or broaden the audience to make a failed request pass.
- Hosted forms (`external_survey`) do not use in-app display conditions or
  targeting flags. Do not attach those fields to a hosted form.
- Omit `appearance` unless customization is needed. `whiteLabel: true` requires
  the organization's white-labelling entitlement (Enterprise). Do not infer it
  from a request for custom colors. Verify entitlement before setting it.
  `surveyPopupDelaySeconds` must be non-negative.
- Leave optional fields unset when unused. Do not fill them with `null` as a
  substitute for omission; question fields and nested objects have different
  nullability rules.

## Create and review the draft

Call `posthog:survey-create` with the resolved configuration. Omit `start_date`
for a draft. If the user already asked for immediate launch, continue through
the readiness check and launch without asking for the same approval again.

Keep the returned survey `id`. Subsequent survey tools use `id`, not a question
ID, feature flag ID, or survey name.

Read the saved survey with `posthog:survey-get`. Review the questions, type,
audience, schedule, response limit, and branding with the user. Show the MCP
survey app when the client supports it; otherwise give a concise text review.
Always include the returned `_posthogUrl`. A saved configuration is not evidence
that an in-app popup has rendered successfully.

For changes, call `posthog:survey-update` after fetching the saved survey.
Questions, conditions, appearance, targeting, and translations may replace
nested values. Preserve unchanged fields and existing question IDs, which link
questions to collected responses. Omit IDs only for new questions.

## Launch and verify delivery

Before `posthog:survey-launch`, confirm:

- The user authorized launch for the reviewed audience and configuration.
- The survey is not archived and has no `end_date` in the past. If reopening an
  existing survey, unarchive it or clear/extend its end date only as authorized.
- For in-app delivery, surveys are enabled in the project and the app's SDK
  supports the requested features. Event-triggered surveys need the actual
  triggering event in the app. Creating an event name in configuration does not
  instrument that event.
- For `api` surveys, the application implementation handles display and event
  capture. Creating and launching the definition does not implement that code.

Use `posthog:survey-launch` with `id`, then verify the returned state. Report
whether the survey is a draft, launched, or awaiting an SDK/setup step. For hosted
forms, return a verified public form URL when available; `_posthogUrl` is the
management page and is not a respondent link.

Use `posthog:survey-stats` or `posthog:surveys-responses-list` to check subsequent
activity. Zero responses immediately after launch do not prove delivery failed.
For a survey that should have been shown, follow `debugging-surveys`.

## Recover from errors

Read the validation field and reason before retrying. For appearance failures,
check branding entitlement and the supplied appearance fields. For targeting
failures, verify cohort support and rule structure. Preserve requested behavior
when correcting inputs; explain any change that affects the audience or branding.

Creation is not idempotent. After a timeout or uncertain result, use
`posthog:surveys-get-all` to find and inspect a possible existing draft before
retrying creation. A matching name alone is not proof that it is the same survey.
