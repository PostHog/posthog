# Enforce email suppression, kill switches, consent, frequency caps, and trust tiers through one send choke point

Status: Accepted | Date: 2026-12-01

## Context

PostHog sends workflow, broadcast, and transactional emails over shared AWS SES infrastructure. High bounce or spam-complaint rates from one project threaten deliverability for every customer sharing the account, and checking opt-outs, suppression lists, or caps inconsistently across entry points (workflows, broadcasts, transactional API, test runs) lets blocked mail slip through or mischarges quota slots.

## Decision

1. **Single send-time choke point (`EmailService` and `RecipientPreferencesService`)**: Every outbound workflow email passes through `EmailService` (`nodejs/src/cdp/services/messaging/email.service.ts`), which enforces in order:
   - Missing recipient check (`email_missing_recipient`).
   - Project-wide kill switches: staff suspension (`email_sending_suspended_at`) and AWS SES tenant enforcement pause (`ses_tenant_status = DISABLED`), cached in `TeamWorkflowsConfigService` with pub/sub invalidation on provider transitions and failing open on lookup errors so infrastructure blips never halt legitimate sends.
   - Per-workflow deliverability pause (`email_sending_paused_at`), which only the explicit resume endpoint clears (updates, publishes, and draft promotions cannot clear it; repeat pauses within the cooldown window require staff resume).
   - Email suppression (`email-suppression.service.ts`): per-team suppression list plus global hard-bounce list. Transactional sends skip marketing opt-outs and frequency caps, but NEVER skip hard-bounce suppression because a hard-bounced address cannot accept mail. `EmailService` strips suppressed `cc`/`bcc` recipients and only aborts when `to` is suppressed with no deliverable fallback. Un-suppressing resets bounce counts, clears the hard-bounce mark and legacy reason, and resets `source` to `BOUNCE` so future bounces can re-suppress (since Node upserts skip `MANUAL` rows to protect user-managed entries).
   - Marketing opt-outs (`$all` and specific category, matched case-insensitively for email addresses) and MX bounce prediction (`mx-validation`, run after opt-outs so opted-out addresses never incur DNS lookups).
   - Per-person marketing frequency cap (`recipient-preferences.service.ts`): atomic Valkey Lua script keyed by step visit so queue delays and retries re-use and slide their own slot timestamp rather than double-counting. Checked LAST so sends skipped by suppression, opt-out, or MX checks never consume a slot. Optional hold window parks capped sends with jitter until the oldest slot frees.
   - Trust-tiered daily team caps (`WORKFLOWS_EMAIL_TIER_*` synced between `posthog/settings/web.py` and `nodejs/src/cdp/config.ts`), supporting `off` / `shadow` / `enforce` rollout modes, failing open on lookup errors, and rescheduling over-cap sends.
2. **AWS SES tenant attribution (`products/workflows/backend/providers/ses.py`)**: Every project's verified domain identities and the referenced configuration sets are associated with a `team-<id>` SES tenant. SES feedback forwarding is disabled on identities because bounces and complaints already flow through configuration-set SNS webhooks.
3. **Whole-hour deliverability health sweeps (`workflow_email_health.py`, `ses_tenant_state.py`)**:
   - Automated bounce/complaint detection reads only completed UTC clock hours (excluding the current partial hour and the hour containing a resume) because `app_metrics2` collapses rows per clock hour with an arbitrary surviving timestamp.
   - Transactional workflows are pooled separately from marketing workflows so their volume neither dilutes nor trips sibling marketing pauses.
   - Both volume gates apply before rate thresholds, ratios clamp to 100% (sends count at send time while feedback arrives asynchronously), and an AWS tenant pause immediately demotes the team's sending tier.

## Consequences

- Batch trigger audience limits key on the resolved email template ID (`hog_flow_sends_email`) rather than the declared action type, preventing mislabeled function steps from bypassing email tier caps; send-time buckets bound any race where an email step is added after a batch queues.
- First-time SES tenant sync suppresses notifications for healthy teams so rollout does not mass-email, while already-paused or high-impact tenants notify immediately.
- Staff kill switches take precedence over AWS tenant reinstatement emails so customers never receive a "re-enabled" email while a staff suspension still blocks sends.
