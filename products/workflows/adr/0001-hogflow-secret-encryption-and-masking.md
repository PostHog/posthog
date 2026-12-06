# Split workflow secret inputs into Fernet-encrypted columns and signed queue references

Status: Accepted | Date: 2026-12-01

## Context

Workflows (`HogFlow`) and destinations (`HogFunction`) carry user-configured credentials such as API keys, webhook URLs with embedded tokens, and OAuth-backed integrations. Storing plaintext credentials inside JSON `actions`, staged `draft` blobs, `HogFlowRevision` snapshots, activity logs, ClickHouse `invocation_globals`, or persisted Cyclotron queue rows would widen the blast radius of any read, log export, or backup leak. In addition, the workflow editor and PostHog AI agent context serialize live workflow state in the browser.

## Decision

1. **Encrypted-at-rest secret split (`HogFlow.encrypted_inputs` and `draft_encrypted_inputs`)**: On save, Django (`products/workflows/backend/presentation/views/hog_flow.py` and `products/workflows/backend/services/hog_flow_writes.py`) splits function inputs marked `secret: true` out of `actions` and `draft` into Fernet-encrypted columns keyed by action ID then input key, mirroring `HogFunction.encrypted_inputs`. API responses never return secret values; they return a `{"secret": true}` presence marker (covering live actions, standalone `trigger`, and staged draft actions).
2. **Scoped secret recovery and duplicate-ID rejection**: On re-save, a `{"secret": true}` marker recovers its stored decrypted value with precedence: legacy plaintext (live then draft), encrypted live map, encrypted draft map (except status-only activations and server-side live rewrites, which pass `live_secrets_only` so staged draft rotations never leak into live). Every write path rejects duplicate action IDs so a crafted duplicate ID cannot recover another step's secret.
3. **Zero plaintext secrets in listings, revisions, activity logs, and agent context**:
   - MCP workflow listings use a metadata-only serializer without `actions`/`edges` (`hog_flow.py`).
   - Revision snapshots and workflow proposals strip secrets before saving, and revision diffs compare secret-free snapshots so secret-bearing workflows do not bump version on every save.
   - Activity logs mask `actions` diffs (`workflowActivityDescriber.tsx`).
   - Frontend agent context (`workflowAgentContext.ts`) fails closed and redacts all input values if template schemas have not loaded, also dropping compiled bytecode that could embed literal secrets.
   - Test runs and worker logs pass all error strings and third-party response bodies through single-pass longest-first redaction (`redactSensitiveValues` in `nodejs/src/cdp/utils.ts`), covering JSON-escaped, Hog-escaped, and bare Bearer tokens, plus webhook URL path/query scrubbing (`cdp-fetch.ts`) and credential-like header names (`Authorization`, etc.) even on free-form header maps.
4. **Signed queue references and rebuildable inputs (rollout-gated)**: Before persisting state to Cyclotron or Kafka (`nodejs/src/cdp/services/job-queue/shared.ts`), when `integrationRefsRollout.isEnabled()` is true, resolved integration inputs are replaced by HMAC-signed references (`integration-input-refs.ts`) bound to team ID and input key so event payloads cannot forge an integration lookup, and rebuildable inputs are omitted (`rebuildable-inputs.ts`) so the worker re-resolves them from current config at execution time. Because both write transformations are gated behind `integrationRefsRollout`, producers still emit the legacy resolved-input payload while the rollout is off, so queue readers and workers must continue accepting both signed references and legacy payloads. `posthog`-type personal connections and `warehouse_source_type` rows are refused as Hog function inputs (`hog-inputs.service.ts`).

## Consequences

- Inline execution paths that bypass `HogFlowManagerService` (such as test runs on staged drafts in `hog_flow.py`) must explicitly fold decrypted draft secrets back into actions before dispatching to CDP.
- Request signers (AWS SigV4, Standard Webhooks) and secret-header mergers read `encrypted_inputs` before `inputs` at fetch time and never write merged credentials back into `queueParameters`.
- Any new secret-bearing field or workflow serialization surface must enforce the same fail-closed stripping and redaction contract.
