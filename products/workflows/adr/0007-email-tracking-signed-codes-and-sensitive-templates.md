# Track production email engagement via SES configuration sets, signed MIME codes, and sensitive-template redaction

Status: Accepted | Date: 2026-12-01

## Context

Workflows and transactional emails need open, click, bounce, complaint, and delivery tracking without double-counting, leaking sensitive payloads (such as login codes or password-reset links), or allowing spoofed tracking webhooks to corrupt metrics.

## Decision

1. **SES-native tracking in production, redirect/pixel in local dev**:
   - Production sends choose between two SES configuration sets (`SES_CONFIGURATION_SET_TRACKED` and `SES_CONFIGURATION_SET_UNTRACKED`, both delivering bounce/complaint/delivery events) via `resolveTrackingEnabled` (`email.service.ts`), combining two independent controls: (1) the explicit message-level toggle (`tracking_enabled === false` on step metadata or `tracking.opens === false` on a code send, which is a hard off for both marketing and transactional sends; absent means tracked), and (2) recipient tracking consent (`EMAIL_TRACKING_PREFERENCE_ID`, stored separately from marketing opt-outs so a recipient can receive mail without being tracked, combined with the team's consent mode), which applies to **marketing sends only** (transactional sends return before the consent lookup when the explicit toggle is not off). Consent lookup failures fail closed to untracked.
   - Local dev/test stacks (Maildev, where SES does not send webhooks) use `EmailTrackingService`'s pixel and redirect handlers so local flows still emit engagement events. In production, the pixel handler does not record opens to prevent double-counting alongside SES webhooks.
2. **Signed MIME tracking code with `EmailTags` fallback (`email-tracking.service.ts`, `helpers/ses.ts`)**:
   - Outbound emails carry signed tracking metadata in `X-PostHog-Tracking-Code` using a compact versioned positional payload, with an unsigned `EmailTags` fallback bounded by SES's 256-character tag limit.
   - SES SNS webhooks (`cdp-ses-webhooks.consumer.ts`) validate topic ARNs against an explicit allowlist, process writes idempotently via atomic upserts/Redis scripts, and keep bounce/complaint dedup marks past the longest health-detector window.
   - Per-link clicks are packed into `app_metrics2` `instance_id` as `<action_id>|<link_index>|<normalized_url>` (splitting on the first two `|` separators only so URLs containing `|` remain intact; URLs truncated at `MAX_LINK_URL_LENGTH` render non-clickable in the UI).
   - Tracked sends optionally append `ph_workflow_run=<invocation_id>` to links on the sender's own domain so web sessions join back to the email that drove them, alongside linear-time UTM tagging (`helpers/utm.ts`).
3. **Sensitive-template redaction**:
   - Email and push steps marked `sensitive` (and every Supabase Auth hook template, which refuses non-sensitive templates at both UI and API boundaries) withhold body, subject, link query strings, and invocation variables from `message_assets`, `hog_invocation_results`, and worker debug logs.
   - Sensitive steps cannot switch to the PostHog sandbox/test sender (which has no `sensitive` toggle) and cannot be re-run from stored snapshots because their variables are stripped.
   - The `sensitive` protection flag on a transactional workflow follows its template and is written exclusively by template sync, so publishing an older revision cannot silently strip protection.
   - `workflowMetricsSummaryLogic.ts` computes open and click rates over `trackedSends` (`email_sent - email_untracked`, both emitted together at send time) rather than `delivered - untracked` (which mixes send-time and webhook-time counts and can go negative).

## Consequences

- SES complaint events remain stored under the `email_blocked` metric name for continuity with historical data.
- `cdp-ses-webhooks.consumer.ts` must flush recorded open metrics even when a batch partially fails, because unique-person counters already incremented and redelivery will not re-increment them.
- Preference-page tokens enforce a minimum 30-day validity window via `iat` (ignoring legacy 7-day `exp` claims) to meet CAN-SPAM requirements.
