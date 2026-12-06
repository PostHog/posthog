# Workflows, Messaging, and CDP Invariants

Load-bearing local invariants and cross-file contracts extracted from inline comments across `products/workflows/`, `products/messaging/`, and `nodejs/src/cdp/`.
Architectural decisions live in numbered ADRs under [products/workflows/adr/](README.md).

## Cross-file sync contracts

- **Duration grammar and step ceilings**: `products/workflows/backend/utils/durations.py`, `nodejs/src/cdp/services/hogflows/duration.ts`, and `products/workflows/frontend/Workflows/hogflows/steps/durations.ts` must share one linear ASCII grammar (`[0-9]`, never `\d` in Python because Python matches Unicode digits). Use `fullmatch` in Python (`$` matches before trailing `\n` in `match`). Delay ceilings (up to 1 year) and `wait_until_condition` ceilings (shorter because waits stay registered with the subscription matcher) are mirrored between `durations.py`, `actions/delay.ts`, `HogFlowDuration.tsx`, `workflowBranches.ts`, and `timeFromTrigger.ts`. Conversion windows and `delay_until` offsets are unclamped by fixed-delay per-unit ceilings.
- **Fixed template IDs and email channel detection**: `_FIXED_TEMPLATE_IDS["function_email"]` in `products/workflows/backend/presentation/views/hog_flow.py`, `products/workflows/backend/utils/batch_trigger_limit.py`, and `products/workflows/frontend/Workflows/hogflows/steps/batchTriggerLogic.ts` must stay in sync. Workers execute function steps by `template_id`, so email gating keys on the resolved template ID rather than declared action type.
- **Draft content fields and row-scoped trigger types**: `DRAFT_CONTENT_FIELDS` and `ROW_SCOPED_TRIGGER_TYPES` in `hog_flow.py` must match `products/workflows/frontend/Workflows/workflowLogic.ts`. `MESSAGING_ACTION_TYPES` and `TRIGGER_TYPES` in `hog_flow.py` / `hog_flow` model must match `workflowTypeFilters.ts` and `workflowsLogic.ts`.
- **Action and trigger schema parity**: `SUPPORTED_ACTION_TYPES` in `products/workflows/backend/models/hog_flow/hog_flow.py` must stay in sync with the `actionHandlers` registry in `nodejs/src/cdp/services/hogflows/hogflow-executor.service.ts` (and the action schemas in `nodejs/src/cdp/schema/hogflow.ts` and `products/workflows/frontend/Workflows/hogflows/steps/types.ts`, including `delay_until`, `tracking_enabled`, `utm_enabled`, `sensitive`, `click_tracking_enabled`, `ignore_frequency_cap`, `push_sensitive`, and `PropertyFiltersOrGroupField` in `products/cdp/backend/validation.py`). `TRIGGER_TYPES` in `hog_flow.py` must stay in sync with `HogFlowTriggerSchema` in `nodejs/src/cdp/schema/hogflow.ts` (all trigger kinds share the `trigger` action handler). An action type accepted by Python without a Node handler throws `Action type '<type>' not supported`, aborting the workflow when the step sets `on_error: 'abort'` or continuing down the step's continue edge otherwise (`on_error` defaults to continuing).
- **Email sending tiers, hard-bounce hold, and batch caps**: `WORKFLOWS_EMAIL_TIER_*` and default batch trigger limits in `posthog/settings/web.py` must stay in sync with `nodejs/src/cdp/config.ts`. `GLOBAL_HARD_BOUNCE_MAX_HOLD` (14 days) in `products/messaging/backend/models/email_hard_bounce.py` must match the global bounce hold interval in `nodejs/src/cdp/services/messaging/email-suppression.service.ts`.
- **Email tracking consent and preference keys**: `EMAIL_TRACKING_PREFERENCE_ID` in `products/messaging/backend/models/message_preferences.py` must match `nodejs/src/cdp/services/managers/recipients-manager.service.ts`; `EmailTrackingConsentMode` in `team_workflows_config.py` must match `team-workflows-config.service.ts`; `ALL_MARKETING_CATEGORY_ID` must match `OptOutOfMessagesConfiguration.tsx`.
- **Internal event boundaries**: `nodejs/src/cdp/managed-alert-events.ts` and `nodejs/src/cdp/read-guarded-internal-events.ts` mirror `products/cdp/backend/internal_events.py`. Read-guarded internal events never persist log text or invocation error text because logs are readable with broader project access. `WORKFLOW_SAFE_INTERNAL_EVENTS` in `products/workflows/backend/models/hog_flow/hog_flow.py` gates which internal events `hog_flow:write` callers can subscribe to (because the internal-events stream carries cross-product payloads with stricter owning-product scopes); pair every new entry with an authorization review and a trigger tile under `products/workflows/frontend/Workflows/hogflows/registry/triggers/`.
- **JWT audiences and dev defaults**: `PosthogJwtAudience` in `posthog/jwt.py` and `ScopedServiceJwtPurpose` in `posthog/scoped_service_jwt.py` must match `nodejs/src/cdp/utils/jwt-utils.ts` and `scoped-service-jwt.ts`; local dev secrets in `posthog/settings/data_stores.py` must match `nodejs/src/cdp/config.ts`.
- **AI classification bounds**: `CLASSIFY_TIMEOUT_MS`, `MAX_CONTEXT_CHARS`, and `MAX_CONTEXT_DEPTH` in `products/workflows/backend/presentation/views/workflow_classifications.py` must stay in sync with `nodejs/src/cdp/async-functions/classify.ts` (Django timeout strictly below Node timeout).
- **Rerun allowlist and cap**: `TYPES_THAT_CAN_RERUN` and `HOG_INVOCATION_RERUN_MAX_COUNT` must match across Django serializers, `nodejs/src/cdp/types.ts`, `nodejs/src/cdp/config.ts`, and `nodejs/src/cdp/rerun/rerun-job.manager.ts`.
- **Push device prefix, app ID keys, and link metrics**: `DEVICE_SUBSCRIPTION_PREFIX` in `nodejs/src/cdp/utils/push-subscription-utils.ts` must match `pushDeviceCheckLogic.ts`. `PUSH_APP_ID_CONFIG_KEYS` in `products/messaging/backend/remote_config.py` must match the reverse lookup in `nodejs/src/messaging/push-subscriptions/push-subscriptions.service.ts`. Per-link click `instance_id` format (`<action_id>|<link_index>|<normalized_url>`) and `MAX_LINK_URL_LENGTH` in `helpers/ses.ts` must match `workflowMetricsSummaryLogic.ts`.
- **Email search text and conversion goal event names**: `_EMAIL_BODY_TEXT_SQL` in `hog_flow.py` must match `workflowSearchMatches.ts`. `goal_event_names` in `conversion_goals.py` must match `rejectsEventName` in `cdp-hogflow-subscription-matcher.consumer.ts`. `canDedupeByEmail` in `cdp-api.ts` must match `batchTriggerLogic.ts`.
- **Integration references**: `IntegrationReference` in `posthog/integrations/references.py` must match `nodejs/src/cdp/utils/integration-reference.ts` (canonical decimal ID or lowercase hyphenated UUID only).
- **Workflow event/task caps and account property allowlist**: `ACCOUNT_CUSTOM_PROPERTY_OPERATOR_ALLOWLIST` in `account_audience.py` mirrors `accountsPropertyFilters.ts`; `MIN_EVIDENCE_SAMPLE` and `EVIDENCE_UNITS` mirror `suggestionEvidence.ts`; `SEND_CALENDAR_MAX_RANGE_DAYS` mirrors `sendDayPickerLogic.ts`; `RESULT_BYTE_CAP`/`RESULT_STRING_CAP`/`RUN_OUTPUT_RESERVED_KEYS` mirror `AiTaskReturns.tsx`/`hogFlowOutputMappingLogic.ts`; `REPUTATION_WINDOW_DAYS` and `WORKFLOW_REPUTATION_LIMIT` mirror `WorkflowsReputation.tsx`.

## `products/workflows/backend/`

- **Django startup isolation**: `owned_workflow_health.py` and `workflow_classifications.py` defer heavy imports (`app_metrics2`/`posthog.schema` and LLM SDKs via gateway client) inside functions so `django.setup()` never pays their import cost.
- **Signals and post-commit publishes**: `HogFlow` `post_delete` and `ses_tenant_state.py` / `workflow_email_health.py` publish Redis cache invalidations and dispatch notification emails strictly inside `transaction.on_commit(...)` so workers never re-read pre-commit rows and rollbacks never send false emails. Bulk writes coalesce worker reload notifications (`hog_flow.py`), and failed reload publishes log rather than failing committed writes.
- **DRF schema and serializer traps**:
  - `HogFlowActionSerializer` places the free-form dict branch FIRST in polymorphic unions so Zod MCP schema parsing does not strip undeclared keys.
  - Server-computed fields (`bytecode`, etc.) are declared optional and stripped in `to_internal_value` instead of `read_only=True`, because `drf-spectacular` includes `readOnly` fields in shared `required` lists.
  - `many=True` action serializer errors flatten `{}` entries in DRF's exception handler; wrap per-action errors keyed by step name.
  - Atomic nested fields (such as sending rate limits) reject partial `PATCH` propagation so a lone `{"period": ...}` cannot skip `count`.
  - `isinstance(data, str)` runs before `data in self.choices` (`hog_flow_fields.py`) so unhashable JSON objects return 400 instead of raising `TypeError` (500).
  - Read serializers pass legacy stored JSON through untouched so malformed historical rows can still load and be repaired.
  - `filter_backends = []` on custom detail actions (revisions, batch jobs, schedules) prevents inheriting the parent viewset's filterset into OpenAPI schemas.
- **Access control and scopes**:
  - Dual-method custom actions (`@action(..., methods=["get", "post"])`) override method-aware scopes (`hog_flow.py`), otherwise personal API keys lose access.
  - Project-wide aggregates and actions (`user_blast_radius`, `reputation`, `metrics_global`, bulk UTM apply, data suggestions, setup status, deleted-flow cancels) require project-level workflow access, never falling back to `has_any_specific_access_for_resource`.
  - Invocation inspection, invocation counts, assets, batch dispatch, and reruns require `person:read` (and `group:read` for test runs and reruns) on top of `hog_flow` scopes so tokens cannot act as person/group existence oracles.
  - Service credentials (`ProjectSecretAPIKeyUser`) are synthetic users that `UserAccessControl` cannot evaluate (`is_service_auth` check).
  - Global `HogFlowTemplate` rows are readable unauthenticated (`hog_flow_template.py`); never store secrets in them and reject all writes to global templates.
- **Security and input bounds**:
  - `integration_usage.py`, `publish_impact.py`, and `storable.py` bound JSON traversal depth (or iterate with an explicit stack) to prevent `RecursionError` on crafted payloads.
  - Email template materialization (`hog_flow.py`) enforces a cumulative materialized byte ceiling across all steps in one request (including lenient saves) to block small-request write amplification.
  - `hog_flow.py` rejects regex/substring/presence operators on Slack channel IDs and avoids `str.lower()` on regex patterns (which turns `\D` into `\d` and breaks RE2 named groups).
  - `data_suggestions/` strips all `{` / `}` braces from model-written copy so tag removal cannot fuse adjacent braces into a new Liquid/Hog tag, omits customer context from internal AI observability traces, and routes EU/US traces to the deployment's own region with threaded flush on Celery exit.
  - `batch_audience_test_accounts.py` rewrites table names by text substitution rather than printing rewritten HogQL AST (printing turns regex operators into plain `match()`, changing null semantics).
  - `ses.py` avoids `"message"` in logging `extra` dicts (`LogRecord` reserves it and raises `KeyError`), enforces a total wall-clock fan-out budget on web requests, reads VDM metrics over whole UTC days only, derives `"__other__"` ISP volume by subtracting named ISPs from identity totals (SES rejects `"Unknown ISP"`), and treats `None` metrics as unknown rather than `0%`.
  - `ses_account_reputation.py` sets `multiprocess_mode="mostrecent"` on Prometheus gauges and preserves the Pushgateway job name so fossil per-PID or orphaned series do not flap alerts.
  - `workflow_email_health.py` pages `HogFlow` rows in batches because `pgbouncer` prevents Django server-side streaming cursors.
  - `HogFlowBatchJobAudienceMember` declares no FK constraint on `team_id` so migrations never lock `posthog_team`.
  - `people_import.py` and `provider_contacts.py` schedule cleanup before commit and cap distinct ID length/illegal values to match `rust/capture` (`CAPTURE_V1_DISTINCT_ID_MAX_SIZE`, `ILLEGAL_DISTINCT_IDS`).

## `products/workflows/frontend/`

- **Kea and router pitfalls**:
  - Never name a hand-written interface `<logic>Props`; `kea-typegen` reserves that name and deletes hand-written copies (`surveyTriggerLogic.ts`).
  - `useActions` alone does not mount a logic; components relying on mount guards (`unsavedSettingsLogic`, etc.) must also mount via `useValues` or `useMountedLogic`.
  - `kea-router` matches routes in declaration order (`manifest.tsx`): literal segments (`new`, tab names) must precede `:id`.
  - List scenes (`workflowsLogic`, `broadcastsLogic`, `transactionalEmailsLogic`) persist filters per `(user, team)` in storage and restore them when navigating back via breadcrumbs with empty query params.
  - Search inputs truncate by Unicode code points (`Array.from(s)`), not UTF-16 `.length`, so emojis are never split into invalid surrogates (`suppressionListLogic.ts`, `messageTemplatesLogic.ts`).
  - Stale async requests discard via kea `breakpoint()` (or explicit request-generation counters) and rethrow on loader failures so `currentPage` does not advance past failed pages.
  - `workflowLogic.ts` compares clean baselines via JSON round-trip rather than `structuredClone` (whose objects can trip `fast-equals` constructor checks), queues saves via `resourceSaveQueue.ts`, tracks save origin (`isAutoSave`) and lifecycle intent per queued save rather than shared reducers, and keeps fixed button slots (`WorkflowActions.tsx`) so autosave never shifts buttons under the user's cursor.
  - `workflowSceneLogic.ts` holds `SIDE_PANEL_CONTEXT_KEY` (not `workflowLogic`) because `sidePanelContextLogic` reads it from the scene's registered logic.
  - `LazyHogFlowTaxonomicFilters.tsx` lazy-loads the workflow variables tab so every logged-in page does not pull in `workflowLogic` and LiquidJS.
- **Timezones, RRule, and Send Calendar**:
  - `rrule` expands recurrences in "fake UTC" (UTC fields hold schedule-timezone wall-clock time so 09:00 stays 09:00 across DST). Always convert fake-UTC instants to real timestamps before comparing against `now` (`rrule-helpers.ts`, `sendCalendarUtils.ts`).
  - Calendar day math runs in UTC (24-hour days), while server range chunking uses epoch milliseconds so DST transitions never push a chunk past `SEND_CALENDAR_MAX_RANGE_DAYS`.
  - Changing schedule timezone reinterprets the existing wall-clock time in the new timezone; `setSchedules` updates reducers atomically without triggering that reinterpretation.
- **Canvas, ELK layout, and UI**:
  - `tileCanvasLayout.ts` disables ELK's model-order strategy (crashes on nested graphs), pins per-arrow ports directly beneath tiles, injects non-empty placeholder labels so ELK aligns split rows, and runs multi-pass port ordering until arrow order stabilizes.
  - `tileCanvasModel.ts` computes branch joins via Cooper-Harvey-Kennedy post-dominators and protects hover cards with a pointer-triangle safe zone (`useMiniFlowSpotlight.ts`).
  - `TileCaption.tsx` and `StepPreview.tsx` carry session-replay masking attributes so customer content and prompts stay out of recordings.
  - `EmailDocumentEditor` freezes its TipTap extension list for component lifetime (reading live values via refs), handles Safari focus retention on button clicks, uses CSS `tan(atan2(a, b))` for 600px card thumbnail scaling (`MessageTemplatesGrid.scss`), and keeps modals mounted across tab switches so unexported canvas edits are not lost.
  - `StepDelay.tsx` / `stepDelayLogic.ts` uses `properties.<key>` (not `event.properties.<key>`) for event expressions because `event` is the event name string in filter globals, and bracket-quotes non-identifier property keys; `customer_analytics.ts` backtick-quotes group type identifiers because bracket access compiles as a separate global lookup.
  - `HogFlowDuration.tsx` and `StepRandomCohortBranch.tsx` mirror raw input text locally while focused (guarding `validity.badInput`, scientific notation `"1e5"`, trailing dots `"3."`, and float summing drift) before clamping to 0..100 or unit ceilings.
  - `WorkflowsPreview.scss` drives empty-state interaction with a single hidden checkbox and `:checked ~` CSS (zero JS timers/state per `building-product-empty-states`), stacking yes/no pairs in one grid cell to avoid layout shift.
  - `QuillWorkflowSaveActions.tsx` keeps menu wrappers at module scope so React reconciles instead of remounting and closing open menus on autosave renders.
  - `WorkflowsReputation.tsx` pins the first line of tier-increase support tickets verbatim because support searches tickets by that prefix (`workflowsReputationLogic.ts`).

## `products/messaging/`

- **Transactional email status and logs**:
  - `transactional_email_status.py` and `transactional_email_log.py` widen "now" slightly to cover Node API clock skew, cap UUIDT 6-byte millisecond timestamps numerically before constructing `datetime` (preventing overflow on crafted IDs), bound `In-Reply-To`/`References` header ID extraction to the newest IDs so bloom indexes stay selective, strip `@email.amazonses.com` / `@<region>.amazonses.com` wrappers from SES `MessageId`, and fail fast instead of scanning 31 days when the index cannot be used.
  - `transactional_email_log.py` caps batched `IN` value sizes to one quarter of ClickHouse `max_query_size`, falls back to `email_status_events` over a short lag window when `email_status` has not caught up, and deduplicates retried Kafka status rows and rescheduled `scheduled` rows.
  - `transactional_email.py` checks `ConnectTimeout` before `Timeout`/`ConnectionError` (inheritance order) and maps deterministic CDP refusal bodies to 4xx instead of retryable 503.
- **Celery broker visibility**: `products/messaging/backend/tasks/tasks.py` keeps retry countdowns strictly below Redis broker's 1-hour visibility timeout so queued retries are not double-delivered, and explicitly flushes PostHog analytics before worker exit.
- **Suppression and opt-outs**:
  - `suppression.py` sorts email addresses before bulk insert to prevent unique-index deadlocks, locks rows before checking/removing complaints so concurrent complaints cannot be removed unconfirmed, and uses `LEAST`/`GREATEST` on timestamps matching Node's `EmailSuppressionService`.
  - `optOutCsvImport.ts` strips leading spreadsheet-safety quote prefixes (`posthog/security/spreadsheet_safety.py`) so PostHog CSV exports re-import cleanly.

## `nodejs/src/cdp/`

- **Prototype pollution and untrusted keys**:
  - Step-ID maps in `cdp-hogflow-subscription-matcher.consumer.ts` and `workflowOverviewLogic.ts` use null-prototype objects (`Object.create(null)`) or `Map` so author-chosen IDs like `__proto__` cannot collide with `Object.prototype`.
  - Legacy destinations (`posthog-laudspeaker-app`, `rudderstack-posthog`) and `property-filter-plugin` check own properties before reading or deleting nested paths.
- **ClickHouse log timestamp deduplication**: `nodejs/src/cdp/utils.ts` sorts log entries and increments colliding timestamps by `+1 ms` in place because ClickHouse deduplicates log rows sharing a timestamp and `HogFunctionMonitoringService` relies on the mutated timestamps staying aligned with the logs product.
- **UTF-16 surrogate-safe truncation**: `nodejs/src/cdp/utils.ts` avoids slicing between a UTF-16 high surrogate and low surrogate so truncated strings remain valid JSON/UTF-8.
- **HogVM async return-value contract**: Every async function handler (`hog-executor-async.service.ts`) must ensure the resumed VM stack receives its return value, either pushed synchronously onto `vmState.stack` or deferred to `executeFetch`/`executeSendEmail`.
- **Execution and error semantics**:
  - `delay_until` unresolved dates and exhausted `conditional_branch` cohort lookup failures ALWAYS abort the run regardless of `on_error` (`continue` would immediately fire a reminder or misroute a cohort member down the non-member edge).
  - `HogFunctionHandler` skips `email` queue routing when `isTest` is true (test runs execute inline and never enqueue to Cyclotron) and suppresses billing/metrics/assets for test runs.
  - `hogflow-executor.service.ts` detects `WorkflowChangedError` as a live edit only when `flow.updated_at` is strictly newer than when the run entered `currentAction`, so pre-existing malformed graphs still fail visibly instead of exiting quietly.
  - `hog-function-filtering.ts` checks error existence with `!== undefined` (not truthiness) so empty-message thrown errors are never treated as success, and copies ClickHouse `elements_chain_*` materialized-column regexes.
  - `cdp-hogflow-subscription-matcher.consumer.ts` unrefs periodic maintenance timers so leaked consumers in tests cannot pin the Node event loop, and uses `Object.prototype`-free `Operation.CALL_GLOBAL` opcode checks (const enums cannot be imported under `isolatedModules`) when scanning bytecode for `inCohort` calls (`conditional_branch.ts`).
  - `persons-manager.service.ts` pauses leader reads briefly after a leader timeout so a degraded leader costs one timeout instead of stalling every person lookup, and overwrites cached person entries when a fresh leader read resolves a replica stub.
  - `legacy-event.consumer.ts` deduplicates migrated `hog_function` rows against `plugin_config` rows by template ID (migrated row wins; oldest wins if duplicate migrated rows exist) and parses both sides before sending so a parse lookup failure fails the batch before any webhook fires.
  - `utils/filter-runtime.ts` output file is excluded in `.oxfmtrc.json` so the staleness test compares exact bytes.
  - `cdp-api.ts` / `batch-coalescer.ts`: `maxBatches` must stay within the consumer's unsettled-task limit because Kafka consumers commit in order and stop fetching at that limit.
  - `utils.ts` / `batch-resolver`: account-audience batch children stamp their account flag at enqueue time (never reading live trigger config on dequeue) and use the account's group key as `distinct_id` while skipping person resolution.
