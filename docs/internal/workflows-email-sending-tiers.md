# Workflow email sending tiers

Every project has a trust tier that caps how much workflow email it can send: a daily cap and a maximum batch audience.
Projects start at the lowest tier and earn higher ones by sending cleanly; dirty rates, AWS tenant reputation findings, suspensions, and long dormancy move them down.
The tiers exist because all workflow email shares one SES account whose reputation pools every project's complaints.
Only workflows that send email are subject to the tiers; SMS, push, and webhook activity is never capped by them.
Transactional email is never delayed by the send-time caps, but it is still charged against them (see Transactional email below).

## Where the pieces live

- Tier state: `email_sending_tier`, `email_sending_tier_updated_at` (dwell anchor), `email_sending_tier_demoted_at` (demotion cooldown anchor), and `email_sending_tier_pinned` on `TeamWorkflowsConfig`.
- Tier movement: a daily Celery sweep (07:15 UTC, after the SES tenant-state reconcile at 07:00) in `products/workflows/backend/services/email_sending_tier.py`.
- Batch audience cap: `get_hogflow_batch_trigger_limit` in `products/workflows/backend/utils/batch_trigger_limit.py`, applied at batch dispatch and shown in the blast radius preview.
- Rate-limited batches: a batch email whose workflow sets a sending rate limit may exceed the tier's batch cap (see Rate-limited batches below). The same function applies it.
- Send-time cap: one Valkey token bucket per team in the CDP email worker (`claimTeamSendingBudget` in `nodejs/src/cdp/services/messaging/email.service.ts`).
- Staff controls: the Email sending panel on the team's page in PostHog Admin (`/admin/console/teams/<id>/`): view state, set or pin a tier, recompute now, suspend or re-enable (`products/workflows/backend/console.py`).
- Audit trail: every tier or pin change writes an `email_sending_tier_changed` row to the team's activity log, with the before and after values and the decision reason (`staff_set` for a tier staff set by hand). Staff rows name the acting user and keep the reason staff typed into the console as `staff_note`. A recompute that leaves the tier where it is writes no row. Sweep and backfill rows carry a trigger with the job type and a per-run id. The rows are staff-only in the activity log (`products/workflows/backend/services/email_sending_tier_audit.py`).
- History: the panel's History link opens the Email sending history tool (`/admin/console/tools/email-sending-history/?team=<id>`), which lists the tier, pin, suspension and re-enable rows newest first, with the reason, the staff note and who made each change.
- Customer surface: the Reputation tab's sending allowance card, shown only while the team is enforced.
  On cloud, a note under the Transactional emails list says those emails count toward the allowance and still go out after it is used up, with a link to the sending reputation docs (`TransactionalEmailsTable.tsx`).
- Agent surface: the `workflows-reputation-get` MCP tool returns the same allowance (`sending_allowance` on `GET hog_flows/reputation`).
- Raise requests: the card's "Request a higher allowance" link opens a support ticket whose hidden context starts with `Email sending tier increase request`, followed by the project ID, tier, usage, and 30-day rates.
  Search tickets for that line to find these requests.
  When the tier sets an email batch's cap, the MCP batch tool's over-cap error points agents at the same link, so they can tell the user how to ask for more.
  Agents cannot file a request themselves.
  The link shows only to accounts that can file a support ticket: a paid or custom plan, an active support trial, or an organization in its first 3 months.

## Configuration

Two sides read their own env vars because the worker never reads Django settings.
Set them together; drift means the UI describes limits the worker does not apply, or the reverse.

Django (`posthog/settings/web.py`):

- `WORKFLOWS_EMAIL_TIER_MODE`: `off` (default), `shadow`, or `enforce`. Unrecognized values read as `off`.
- `WORKFLOWS_EMAIL_TIER_DAILY_CAPS`, `WORKFLOWS_EMAIL_TIER_BATCH_AUDIENCE_CAPS`: comma-separated tables indexed by tier. The shorter table decides the tier count.
- `WORKFLOWS_EMAIL_TIER_MIN_DAYS_AT_TIER`: per-tier dwell before promotion, comma-separated, clamped to the last entry.
- Promotion and demotion knobs: `WORKFLOWS_EMAIL_TIER_RATE_WINDOW_DAYS` (promotion window), `WORKFLOWS_EMAIL_TIER_DEMOTION_WINDOW_DAYS`, `WORKFLOWS_EMAIL_TIER_DEMOTION_COOLDOWN_DAYS` (keep at least as long as the demotion window), `WORKFLOWS_EMAIL_TIER_INACTIVITY_DECAY_DAYS` (0 disables decay), `WORKFLOWS_EMAIL_TIER_MIN_ACTIVE_DAYS`, `WORKFLOWS_EMAIL_TIER_MIN_DAILY_USE_RATIO`, `WORKFLOWS_EMAIL_TIER_MAX_COMPLAINT_RATE`, `WORKFLOWS_EMAIL_TIER_MAX_BOUNCE_RATE`, `WORKFLOWS_EMAIL_TIER_COMPLAINT_RATE_MIN_SENDS`, `WORKFLOWS_EMAIL_TIER_COMPLAINT_COUNT_BACKSTOP`, `WORKFLOWS_EMAIL_TIER_BOUNCE_RATE_MIN_SENDS`.
- Trusted floor: `WORKFLOWS_EMAIL_TIER_TRUSTED_FLOOR_TIER` (0 disables the floor), `WORKFLOWS_EMAIL_TIER_TRUSTED_MIN_SCORE`.
- `WORKFLOWS_RATE_LIMITED_BATCH_MAX_DAILY_SHARE` (default `0.5`) and `WORKFLOWS_RATE_LIMITED_BATCH_MAX_DAYS` (default `7`): which sending rates raise the batch cap, and by how much. Django only, because the worker applies the rate limit and the daily bucket, not the audience cap.
- `HOGFLOW_BATCH_TRIGGER_ELEVATED_TEAM_IDS`: the pre-tier allowlist. It overrides the tier entirely, so a saved tier does nothing for a listed team.

Worker (`nodejs/src/cdp/config.ts`):

- `EMAIL_TEAM_SENDING_CAP_MODE`: `off` (default), `shadow`, or `enforce`.
- `EMAIL_TEAM_SENDING_CAP_DAILY_BY_TIER`: must mirror the Django table. An unusable table, such as one with a non-integer entry, falls back to the worker's built-in default table.

All of these reach production as environment variables through `posthog/charts` (with any secret values via `posthog/secrets`).
Charts sets both modes to `enforce` in every environment, so the rollout order below is complete there. The cap tables are not set there, so each side runs on its code defaults, and a change to a default table takes effect on deploy.

## Rate-limited batches

The daily cap is one allowance that all of a project's workflows share.
The batch cap equals the daily cap by default, so one batch cannot hold the project's other workflows up for days.
A sending rate limit removes that risk when it is slow enough, so it raises the batch cap:

- The rate qualifies when it sends at most `WORKFLOWS_RATE_LIMITED_BATCH_MAX_DAILY_SHARE` of the daily cap per day, counted in whole emails per hour.
- A qualifying rate raises the cap to what it sends in `WORKFLOWS_RATE_LIMITED_BATCH_MAX_DAYS` days, when that is more than the tier's batch cap.
- A faster rate, or no rate limit, keeps the tier's batch cap.

The blast radius preview takes the rate limit as `email_sending_rate_limit` and returns `rate_limited`: the fastest qualifying hourly rate, the day limit, and the cap at that rate.
The broadcast wizard uses it to suggest a qualifying rate, with a one-click button on the recipients, schedule, and review steps.
The reputation endpoint returns the largest rate-limited batch as `rate_limited_max_batch_audience`, which the Reputation tab shows in the tooltip of the batch cap.
Batch dispatch reads the rate limit stored on the workflow.
The worker paces each send with the workflow's live rate limit.
So while a batch that a rate limit raised still has runs in the worker's queue, the API rejects any change to that rate limit. When the worker cannot report the count, the API rejects the change.
Dispatch records the cap it sent on the batch job (`max_audience_size`) under the workflow's row lock, and the lock reads that record, so a later tier change or step edit does not release it.

## Moving down a tier

Bad sending rates are the main reason a project moves down, and the reason customers ask about most.
The daily sweep (07:15 UTC) reads the project's workflow email metrics for the last 7 days:

- `email_sent`: every email sent.
- `email_bounced_hard`: hard bounces only. Soft (transient) bounces never count.
- `email_blocked`: spam complaints. SES complaint events are recorded under this name.

The rates are bad when either limit is crossed:

| Signal                                   | Bad when                                         | Not checked when                         |
| ---------------------------------------- | ------------------------------------------------ | ---------------------------------------- |
| Spam complaint rate (complaints / sends) | Above 0.1%, more than 1 complaint in 1,000 sends | Under 1,000 sends and under 3 complaints |
| Hard bounce rate (hard bounces / sends)  | Above 2%, more than 1 hard bounce in 50 sends    | Under 200 sends                          |

A small project still moves down when it collects 3 or more complaints, because 3 complaints is always over 0.1% below 1,000 sends.
A week with no sends at all still counts 3 or more complaints as bad, because complaints arrive hours or days after the send.
Above 1,000 sends, only the rate counts.

With the default settings:

| Sends in the last 7 days | What went wrong       | Result                                    |
| ------------------------ | --------------------- | ----------------------------------------- |
| 5,000                    | 3 complaints (0.06%)  | Stays                                     |
| 2,000                    | 3 complaints (0.15%)  | Moves down                                |
| 1,000                    | 1 complaint (0.1%)    | Stays: the limit is above 0.1%, not at it |
| 400                      | 2 complaints (0.5%)   | Stays: under both complaint floors        |
| 400                      | 3 complaints (0.75%)  | Moves down                                |
| 0                        | 3 complaints          | Moves down                                |
| 500                      | 15 hard bounces (3%)  | Moves down                                |
| 150                      | 15 hard bounces (10%) | Stays: under the bounce floor             |

Two other signals move a project down one tier the same way:

- AWS reports a `HIGH` reputation impact for the project's SES tenant.
  AWS divides complaints by mail to feedback-loop domains only, so it can flag a project whose rates look clean here.
- A workflow auto-pause, but only when `WORKFLOWS_EMAIL_TIER_AUTO_PAUSE_METRIC_NAMES` names the metrics to watch.
  The list is empty by default, so this signal is off.

How far and how often:

- Bad rates, a `HIGH` AWS impact, or an auto-pause move the project down one tier per run.
- After one of those moves, the project cannot move down for those reasons again for 7 days.
  By then the week that caused the move has left the window, so a second move needs new bad sends.
  The window is cut on whole UTC days, so bad rates and auto-pauses also wait until the day of the last move has left it. A `HIGH` AWS impact still moves the project down.
- A staff suspension, or an AWS-paused tenant, drops the project straight to tier 0.
- A project above tier 0 that sends nothing for 30 days moves down one tier, then one more for every further 30 days. Inactivity stops at the trusted floor, so a dormant trusted project keeps tier 3.
- Pinned projects never move automatically.

While the tier is enforced, a move for bad rates, AWS impact or an auto-pause sends an in-app notification and an email to project admins.
Trusted floor raises, inactivity moves, suspension drops, admin recomputes and the backfill send nothing.

## Moving up a tier

A project moves up one tier per run when all of these hold:

- The project held its current tier for the dwell time: 3, 3, 3, 5, 5, 7, 7 and 7 days for tiers 0 to 7.
- The project used its tier: on at least 2 separate days since the tier was set, it sent at least half the tier's daily cap. The day the tier changed does not count.
- The rates over the last 30 days are clean, by the same limits as above.
  A bad week therefore blocks promotion for about 30 days, after the 7-day demotion cooldown has ended.
- AWS reports no reputation impact for the tenant. A `LOW` impact does not move a project down, but it stops it moving up.

A promotion sends an in-app notification only.

## Trusted floor

A trusted account skips the dwell and the use bar and moves straight to the floor, tier 3.
It qualifies when all of these hold:

- Its organization has an active subscription and a Billing trust score of at least 7 on any product, which means it paid an invoice in the last 90 days or is on an annual plan.
  Billing counts a free trial as an active subscription with the same score as most paid plans (3), so the score bar keeps trials out.
  An unsynced subscription (`NULL`) or a missing score does not qualify.
- The project's rates inside the 30-day window are clean. For the floor, the rates count on any number of sends, because the floor skips the volume bar that otherwise backs up a small sample.
- AWS has synced the project's tenant as enabled with no reputation impact.
- The project was never demoted, suspended by staff, or paused by AWS.

A qualifying project does not need to have sent anything.
It gets the floor as soon as AWS reports its tenant as enabled with no reputation impact, without waiting for the daily sweep, so its first sends are not held to the tier 0 cap.

## Transactional email

An email step categorized as transactional is never delayed by the send-time bucket, in any mode.
A password reset or a receipt that arrives two hours late has already failed the person waiting for it, so pacing it achieves nothing that dropping it would not.
This matches the billing quota, which transactional email already bypasses.

The send still drains the bucket by what it costs, so transactional volume displaces the project's marketing while tokens remain.
A project that spends its whole allowance on transactional email has nothing left for marketing, which is the intended trade.

The charge does not bound the exemption.
The bucket records no debt, so once a project empties it further transactional sends cost nothing and this cap stops pacing it.
A project that labels all of its email transactional is therefore not paced per team at all.
No other control bounds that volume per project either.
The SES account rate limiter, which every send still passes, paces the whole account rather than one project.
What is left is suspension, and the daily sweep demoting the project on its complaint and bounce rates after the fact.
Making the cap itself bound the case needs overdraw in the shared token bucket, which is a change to `RateLimiterService` and is not done here.

The category is self-declared in the email step, same as everywhere else it is read.
That is not a new trust boundary: the same field already exempts a send from recipient opt-outs and from the billing quota, both larger levers than pacing.

`cdp_team_email_cap_delayed_total{mode="transactional"}` counts transactional sends that a cap would have delayed.
They are kept out of `mode="shadow"` so the shadow counts stay a true forecast of what enforce would delay.
A project appearing there often is spending more on transactional than its tier allows, which is the signal to check the categorization or raise the tier.

## PostHog test sender

Sends through the PostHog test sender (the `email_sandbox` step, named the sandbox sender in code) never feed a project's tier.
They go through a separate SES tenant and configuration set and record none of `email_sent`, `email_bounced_hard` or `email_blocked`, so the sweep never sees them.
They never draw from the team bucket either.
The PostHog test sender has its own controls: recipients limited to verified organization members, daily caps, suppression, the staff organization block in `/admin/workflows/sandboxsenderorganizationblock/`, and the SES tenant pause.

Every workflow the API returns carries a `warnings` list.
While the workflow's live steps send through the PostHog test sender, the list holds one `test_sender_live` warning, whose message points to the sending domain setup.
The MCP enable and publish tools add a note asking the agent to pass that message on to the user.
The warning clears once the live steps move to a verified sender.

## Rollout order

1. Merge and deploy with both modes `off`. The daily sweep starts computing and storing tiers immediately.
2. Run `python manage.py backfill_workflows_email_sending_tiers` per region, read the printed distribution, then re-run with `--apply`. This lands established senders on their earned tier in one step.
3. Set both modes to `shadow` via charts. Nothing is delayed; would-be delays log and count in `cdp_team_email_cap_delayed_total{mode="shadow"}`. Watch that against real traffic.
4. Set both modes to `enforce`. Enforcement applies to every team at once; the Reputation tab's allowance card appears at this point.
   Never set the Django mode to `enforce` on a deployment whose email worker does not carry the send-time caps: the batch audience cap alone can be sidestepped by editing a workflow while a batch is queued, and the send-time bucket is what bounds that.
5. To back out, set the modes back to `off`; the tiers keep computing and nothing else changes.

## Known limits

- The batch audience cap is decided when the batch is dispatched. Adding an email step to the workflow while a batch is queued does not re-cap it; the send-time bucket still caps every email at execution. This is why enforcement requires the worker caps to be deployed (see the rollout order).
- The rate limit lock counts every in-flight run of the workflow, not only the raised batch's runs, so other runs of the same workflow can hold it longer.
- Test-panel sends bypass the team bucket on purpose, matching the per-workflow rate limit.
- Rescheduled emails keep their email queue priority while waiting. After a team-cap, workflow-pacing, or SES-throttle retry, the workflow restores its origin queue and priority when it next leaves the email queue. A push notification retried while the workflow is on the email queue behaves the same way and waits at the priority of its own message category.
- A send of a team in `CDP_EMAIL_SES_ONE_ATTEMPT_TEAMS`, or any send with files, makes one SES attempt on a new connection. An SES throttle, a 429 or a throttle error name, reschedules the send, because SES read that attempt and refused it. An editor test send runs inline, so a throttle fails it instead. A send whose request never left the worker retries up to 10 times, a budget it shares with retries after a failed attachment load: its DNS lookup, connect or TLS handshake failed, or the attempt never started. Every other failure is final. When SES answered with a 5xx or the answer was lost, SES may already have sent the email, so the send fails as `email_failed` and is never sent again.
- With `CDP_SES_RATE_LIMIT_METER_TEST_SENDS` on in cdp-api, a live editor test send claims one global SES bucket token per to, cc and bcc recipient right before the SES call. When the bucket cannot cover the whole claim, the test send takes nothing, fails, and asks the user to try again in a few seconds. When the send has more recipients than the bucket can ever hold, it fails and asks the user to remove some recipients. The email worker records its own capacity and refill rate on the bucket at each dequeue claim, and the bucket's other callers, such as cc and bcc charges and sandbox sends, leave them alone. A test send refills the bucket at that rate up to that capacity, the way the worker would, then takes its tokens, so it neither drops the worker's refill nor lets the worker refill over its debit. Until the worker's first claim after a deploy, a test send refills at cdp-api's own `CDP_SES_RATE_LIMIT_REFILL_PER_SECOND`, so keep that at or below the worker's. When Valkey fails or its reply is lost, the test send counts as `error` and proceeds without a confirmed claim, and the bucket may or may not have taken its tokens. When the flag is on but cdp-api has no SES rate limiter Valkey, the test send counts as `unconfigured` and proceeds unmetered. Off, the flag only counts the recipients as `shadow` in `cdp_email_ses_test_send_tokens_total` and makes no Valkey call.
- A send without files of any other team takes the pooled keep-alive connection, where the SDK retries a 5xx, a lost answer and a throttle up to 3 attempts in all. After an attempt that may have reached SES, a throttle or a retry that never reached SES ends the send as `email_failed`, because a resend could send the email twice. Removing a team from `CDP_EMAIL_SES_ONE_ATTEMPT_TEAMS` switches its sends back to this path on the next worker deploy.
- A send that could not reach SES is charged again when it retries, against both the team cap and the workflow pacing, so its first attempt counts once more than the email it sends. A retry after a failed download keeps its team cap charge and claims the workflow pacing again. Only a job that an older worker queued can still carry a saved pacing claim, which spares it the second claim.
- Transactional sends are charged but never delayed, so a team whose transactional volume alone exceeds its tier can hold its own marketing at zero (see Transactional email below).
- The bucket is a token bucket: a full idle bucket plus refill allows up to roughly twice the stated cap in the very first period. The bucket TTL exceeds the refill period so this does not recur from idling.
- A denied send parks until the bucket has refilled enough to cover it, instead of retrying on a fixed few-minute cadence.
  The computed wait is capped at one hour and then jittered 1x to 2x, so a parked send can wait just under two hours between attempts.
  The wait reserves nothing: a competing send can take the tokens first, and the send parks again.
  Capacity that arrives early is only noticed when the send wakes.
  After a manual tier raise, a capped team's backlog can sit still for up to two hours.
  A send denied because the limiter itself failed keeps the token bucket cadence, at most 5 to 10 minutes.
- Gmail provides no per-message feedback loop, so complaint rates (ours and AWS's) cannot see Gmail complaints at all.
- The `HOGFLOW_BATCH_TRIGGER_ELEVATED_TEAM_IDS` allowlist elevates a team to the top tier in Django only: the UI, the admin, and the batch audience cap show top-tier numbers, but the worker's send-time bucket reads the stored tier. An allowlisted team below the top tier is therefore throttled at its stored tier while being told otherwise, and its shadow-mode delay counts overstate real impact. Before enforcing, pin each allowlisted team at the top tier from the Django admin and empty the allowlist, rather than plumbing the list into the worker.
