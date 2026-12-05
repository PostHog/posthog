# Run provider migrations in Temporal with opt-outs before contacts and linear-time template conversion

Status: Accepted | Date: 2026-12-01

## Context

Teams migrating from Customer.io, Mailchimp, Mailgun, Postmark, or Resend import suppression lists, opt-outs, contacts/segments, templates, images, and automations into PostHog (`products/messaging/backend/provider_imports/`, `products/messaging/backend/temporal/`, `products/workflows/backend/services/customerio_import/`, `products/workflows/backend/services/resend_import/`). Importing contacts before opt-outs risks emailing unsubscribed or hard-bounced recipients; multi-day provider list scans outlive web requests and Celery visibility timeouts; and converting untrusted third-party HTML/template markup with naive regexes risks catastrophic backtracking, broken Outlook VML, or XSS/escaping regressions.

## Decision

1. **Temporal-backed resumable per-step pipelines (`products/messaging/backend/temporal/`)**:
   - Provider imports execute as Temporal workflows (`workflow.py`) with activity-level retries (not workflow retries, so completed steps never re-run) and short heartbeat timeouts so dead workers fail over quickly and resume from the last committed checkpoint page.
   - Each page write commits its PostHog rows, counts, and checkpoint inside one transaction; steps are independent so one step failing does not block unrelated data. Cleanup runs in two passes (`runs.py` and `workflow.py`): `finish_run` (`finish_provider_import_run_activity`) deletes staged contacts before closing the run so a storage error retries the finish, and on the patched workflow path (`STAGED_CONTACTS_CLEANUP_PATCH`), a nested `finally` block runs a second `discard_staged_contacts_activity` pass after `finish_provider_import_run_activity` (including on failure, cancellation, or even if finish failed). The second pass after a successful run close is what stops a canceled activity still winding down from leaving late staged contacts behind.
   - Full-access provider API keys live only on the run record and are cleared when the run finishes (`base.py`). Request-path key validation uses short timeouts without rate-limit waits.
2. **Ordering and prerequisite enforcement: opt-outs and suppressions before contacts**:
   - Every provider importer schedules opt-out and suppression steps ahead of contact imports and cohort population, and contact steps that declare prerequisite exclusion steps (`ImportStepSpec.requires`, for example Resend's `contacts` requiring `suppressions`, `opt_outs`, and `topic_opt_outs`) enforce them at execution time: although Temporal logs non-cancellation `ActivityError`s and continues invoking later steps (`workflow.py`), `_check_required_steps` in `runs.py` raises `ImportStepBlocked` before reading contacts or building cohorts whenever any required step in the run did not complete.
   - Suppression rows sort deterministically before bulk insert to avoid unique-index deadlocks (`suppression.py`); hard bounces outrank soft/unsubscribe entries because only hard bounces block transactional email; opt-outs record every casing spelling the provider returned because sends match opt-outs by address and normalize per channel; deleted templates still reserve their keys so re-imports never resurrect user-deleted templates or clobber code-email keys.
   - Contacts ingest via capture batches (`provider_contacts.py`, `people_import.py`) that persist acknowledged event IDs across retries (since capture re-ingests resent acked events), wait for ingestion with bounded deadlines, and populate per-segment cohorts atomically.
3. **Linear-time, HTML-context-aware template conversion**:
   - Converters (`handlebars_liquid.py`, `html_context.py`, `mailchimp_templates.py`, `mailgun_go.py`, `mailgun_templates.py`, `postmark_templates.py`, `customerio_import/liquid.py`, `resend_import/translator.py`) track HTML parsing context (text, quoted/unquoted attributes, URL attributes, `<title>`/`<script>`/`<style>`) with bounded tag lengths and explicit budgets so unclosed tags or deeply nested sections run in linear time and cannot exceed Liquid's parser limits.
   - Image copying (`provider_imports/images.py`, `unlayer_images.py`, `customerio_import/images.py`) uses bounded regex scans rather than DOM parsers so Outlook conditional-comment VML and existing HTML stay byte-for-byte intact, enforces per-run time/count/size budgets, re-verifies user media access in background tasks, and uses socket `read1` deadlines (`remote_images.py`) so slow hosts cannot pin workers.
   - Unsupported automation conditions (such as ORs inside flat AND lists or unmappable Customer.io/Resend operators) compile to explicit never-matching placeholders plus import notes rather than being dropped (dropping a filter would broaden sends to unintended people), and placeholder webhook URLs use `.invalid` (RFC 6761) so unfinished drafts cannot reach real hosts.

## Consequences

- Provider-specific cohort names and description prefixes (for example `" (from Resend)"` and Customer.io segment description prefixes ending with a full stop so segment 1 never matches segment 15) are load-bearing lookup keys and must remain stable across releases.
- Templates shared org-wide or globally skip copying Unlayer images into a single team's media library so deleting that team's copy cannot break other teams' workflows.
- Multi-region providers (Mailgun, Customer.io) keep per-region/account namespacing (with hash suffixes on Mailgun template keys) so EU and US templates cannot collide.
