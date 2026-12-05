# Authenticate Node-to-Django and Django-to-CDP calls with per-purpose HS256 JWTs and inline async budgets

Status: Accepted | Date: 2026-12-01

## Context

Workflows and CDP make bidirectional internal HTTP calls: Django triggers reschedule sweeps, run cancellations, step resumes, and transactional email sends on CDP, while Node CDP workers call back into Django for AI task creation, Signals scout runs, AI classification, Replay Vision scans, static cohort mutations, message opt-outs, and customer-analytics/conversations actions. Sharing one fleet-wide `INTERNAL_API_SECRET` across every tier allows a key leak or compromise in one service to forge calls to unrelated endpoints. Meanwhile, routing internal Django calls through the generic queued `fetch` path would either trip SSRF private-IP guards or pay full queue round-trips for fast internal operations.

## Decision

1. **Narrow per-purpose HS256 JWTs**: Each service-to-service relationship uses its own `ScopedServiceJwtPurpose` on the Python side (`posthog/scoped_service_jwt.py`, `products/workflows/backend/service_jwt.py`) paired with a matching `ScopedServiceJwt` in Node (`nodejs/src/cdp/utils/scoped-service-jwt.ts`, `jwt-utils.ts`).
   - Keys are comma-separated newest-first strings (first signs, all verify) for zero-downtime key rotation, trimmed identically on both sides.
   - Verification pins `HS256`, audience, and expiry, and fails closed when unconfigured in production (returning no verifier when the key string is empty or malformed like `","`).
   - Separate keys isolate minting tiers: web workers mint cancels, Celery/Temporal workers mint step resumes and reschedules, and CDP workers mint each workflow-step callback purpose independently.
2. **JWT claims are authoritative**: Internal workflow step endpoints (`workflow_step_auth.py`, `workflow_scout_runs.py`, `workflow_vision_requests.py`, etc.) read `team_id` and `workflow_id` strictly from the verified JWT, never from the request body, and re-check that the workflow still exists so a token cannot spend resources after its workflow is deleted.
3. **Token lifetime matches delivery model**:
   - Inline async handlers (`nodejs/src/cdp/async-functions/internal-api-call.ts`) call Django directly outside the SSRF-guarded external fetch path, minting a short-lived token fresh per attempt and sharing a per-invocation `consumeInlineAsyncBudget` cap (`hog-executor-async.service.ts`) so inline I/O cannot hold a worker slot unbounded up to the VM step cap.
   - Staged/queued fetches (such as `run-scout.ts`) mint tokens whose TTL spans the fetch retry chain and pair them with workflow-scoped idempotency keys (`workflow_scout_runs.py`) whose cache TTL outlives the JWT so retries after a Temporal run closes still deduplicate cleanly.
4. **Legacy `INTERNAL_API_SECRET` freeze**: Existing internal endpoints (such as batch blast-radius queries in `hogflow-batch-person-query.service.ts`) remain on `INTERNAL_API_SECRET` only until migrated; no new internal caller may adopt `INTERNAL_API_SECRET`.

## Consequences

- Adding a new internal workflow action requires provisioning a dedicated secret env var in both Django and Node (with matching local dev defaults in `posthog/settings/data_stores.py` and `nodejs/src/cdp/config.ts`) and registering its audience enum on both sides.
- Any Django endpoint called inline by CDP workers (for example `workflow_classifications.py`) must bound its own upstream timeout strictly below the Node caller's timeout so the worker receives a structured 503 instead of aborting on a client timeout.
- Upstream 401/403 errors between Django and CDP are translated rather than passed raw to browsers, preventing frontends from mistaking a service-auth fault for an expired user session.
