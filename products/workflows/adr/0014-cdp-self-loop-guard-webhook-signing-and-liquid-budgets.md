# Guard self-capture loops, sign outbound webhooks at fetch time, and enforce per-invocation Liquid budgets

Status: Accepted | Date: 2026-12-01

## Context

CDP destinations and workflows run arbitrary tenant-authored Hog and Liquid templates on shared multi-tenant Node workers and issue outbound HTTP requests. Three production hazards arise: destinations or workflows can capture back into their own project (or reply in Slack/GitHub) creating infinite feedback loops; requests signed at enqueue time fail on retry once AWS SigV4 or Standard Webhooks timestamps expire; and adversarial or deeply nested Liquid templates or regexes can stall or OOM the shared worker event loop.

## Decision

1. **Self-loop guards on capture and internal triggers**:
   - Before signing an outbound fetch (`hog-executor-async.service.ts`), if the target URL matches a PostHog ingestion host, CDP checks team ownership and increments a per-function hop counter in the event payload, refusing execution past the hop cap. External fetches pay only the cheap URL check, and lookup errors fail open so the guard never breaks legitimate destinations.
   - Internal-event triggers for Slack and GitHub (`cdp-internal-event.consumer.ts`, `trigger.handler.ts`) exclude messages posted by PostHog's own connected app at eligibility time (not via stored trigger filters, which API/MCP-created workflows may omit). Test runs mirror these checks and verify integration `team_id` ownership so a test payload cannot probe another team's Slack `app_id`.
   - Workflow webhook triggers strip the execution-count property from trigger data (`cdp-source-webhooks.consumer.ts`) so downstream workflow steps can still capture events legitimately.
2. **Fetch-time request signing (`aws-sigv4.ts`, `standard-webhooks.ts`, `hog-executor-async.service.ts`)**:
   - AWS SigV4 and Standard Webhooks signatures expire within roughly 5 minutes. Queue payloads carry only input-key references and (for Standard Webhooks) the stable `webhook-id` used for receiver deduplication.
   - Immediately before EVERY fetch attempt (including retries), the executor merges secret headers, applies the self-loop guard, strips inherited `Authorization`/`X-Amz-Date`/`webhook-*` headers, resolves credentials (`encrypted_inputs` first, then `inputs`), and computes fresh signatures without writing signing artifacts or secret headers back to `queueParameters`.
   - Standard Webhooks validates a minimum 24-byte decoded secret at send time; AWS SigV4 treats malformed percent-encoding in query segments as opaque rather than throwing `URIError`.
   - `cdp-fetch.ts` preserves status 500 with real client error details on aborts (unpacking `AggregateError` causes), retries stale keep-alive errors once on a fresh connection, never retries SSRF/security/validation errors, emits ops-attributed logs on blocked requests, and safely shadows getter-only `DOMException.message` via `Object.defineProperty` when scrubbing URLs.
3. **Multi-tenant LiquidJS and host-function resource budgets (`liquid.ts`, `transformation-functions.ts`, `durations.py` / `duration.ts`)**:
   - LiquidJS (`liquid.ts`) enforces per-invocation time, constructed-value allocation, and O(1) string-length output budgets across all string leaves of an invocation so literal passthrough of large emails with inline base64 images remains allowed while expansion bombs fail only their own invocation.
   - Array-iterating expression filters (`where_exp`, `find_exp`, etc.) are replaced with throwing stubs (not unregistered, because unknown filters act as identity in LiquidJS). Filesystem partials are disabled via an in-memory map.
   - Unlayer HTML-entity decoding inside `{{ }}` / `{% %}` runs in a single linear forward pass; Customer.io `currency` filter validates locales against fixed tables instead of `Intl.Locale` and caches formatters in a bounded map.
   - User-supplied regexes in transformations and action matchers use linear-time RE2 (`posthog-filter-out-plugin`, `action-matcher.ts`); `detect-browser` user-agent input is capped at 1024 bytes; property flattening runs as an in-place linear host function capped by key count and total bytes (`transformation-functions.ts`); and workflow durations share one linear ASCII grammar across Python, Node, and TypeScript (`[0-9]`, never `\d` in Python).

## Consequences

- `test-run` fetches report only target origins (omitting path, query, and credentials) to activity logs.
- Every new outbound signing scheme added to CDP must follow the fetch-time input-reference contract rather than pre-signing in Hog bytecode.
- Adding a new Liquid filter or host function must bound its worst-case runtime per call because the Hog VM timeout and LiquidJS render deadline check only between operations/nodes.
