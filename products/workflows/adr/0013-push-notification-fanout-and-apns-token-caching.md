# Fan out push sends in Node with encrypted per-device tokens and signing-key-hashed Valkey APNs caches

Status: Accepted | Date: 2026-12-01

## Context

Workflow push notifications target multiple channels (FCM and APNs) and multiple registered devices per person. The Hog VM can suspend on only one async call per step execution, APNs rate-limits provider JWT refreshes (`TooManyProviderTokenUpdates` 429) if pods mint tokens independently, client-captured person properties can be forged via `$set`, and retrying after partial multi-device delivery would spam devices that already received the notification.

## Decision

1. **Node-side multi-channel and multi-device fan-out (`PushNotificationService`)**:
   - The Hog push template issues a single async call (`sendPushNotification`), and Node (`nodejs/src/cdp/services/messaging/push-notification.service.ts`) fans out across every configured FCM and APNs integration (`integration_multi`) and every registered device token for the recipient.
   - When a step names a recipient other than the run's own person, Node performs an uncached person lookup (never falling back to the run's person on miss) because pushes cannot be recalled and cached reads could hit unregistered devices.
   - Only workflow push steps may target another person, because opt-out and frequency-cap checks run only there.
2. **Encrypted per-device token storage and dead-token pruning (`push-subscription-utils.ts`)**:
   - Device tokens live on person properties under `<prefix><app>:<digest>` (one device per key) and legacy `<prefix><app>`, capped per send in deterministic sorted key order.
   - Every token MUST decrypt cleanly with the server's Fernet keys; plaintext values injected via public `$set` capture are ignored rather than delivered to.
   - When APNs returns `410 Unregistered` or FCM reports an unregistered token, Node emits a `$unset` person update for only the keys holding that token, removes those keys from a cloned recipient snapshot (never mutating shared person objects across sibling invocations) so retries do not re-send to dead tokens, and records a skip rather than a failure.
3. **Partial-delivery no-duplicate retry contract**:
   - Across devices of one person, a terminal failure on one device never masks a retriable failure on another; however, if at least one device succeeded, the step does NOT reschedule because retrying would double-deliver to devices already reached.
   - When all attempts fail retriably, `queueParameters` are restored before rescheduling (clearing them would resume the Hog VM on an empty stack), using the longest `Retry-After` across throttled channels, and terminal metrics, billing, and `message_assets` emit once on the final outcome.
4. **Signing-key-hashed APNs JWT caching in Valkey**:
   - APNs provider JWTs are cached in Valkey keyed by a cryptographic hash of the signing-key material (not team ID or key ID, which are tenant-controlled and could otherwise collide across tenants).
   - First-write wins on concurrent ES256 mints, refresh claims enforce a minimum window to prevent `TooManyProviderTokenUpdates` 429s, tokens expire strictly under Apple's 1-hour limit, and an insertion-ordered bounded in-memory Map backs fallback during Valkey outages.
5. **Mobile SDK payload contract and open tracking (`push-open-tracking.ts`)**:
   - User custom data spreads BEFORE reserved `aps`/`image_url` keys so custom data cannot overwrite notification controls. Background pushes omit alert/sound keys (Apple drops background pushes with user-visible `aps` fields); iOS via FCM places `subtitle` and alert fields in APNs overrides.
   - Payloads stamp a `posthog` correlation object (`workflow_id`, `action_id`, `invocation_id`, `parent_run_id`). Because `$push_notification_opened` is client-emitted and spoofable, `push-open-tracking.ts` counts `push_opened` only when the workflow ID resolves to a workflow owned by the same team that captured the event.

## Consequences

- Protected/sensitive push steps omit raw FCM/APNs error bodies from debug logs because providers can echo rejected notification text.
- Push token CSV imports (`push_token_import.py`) encrypt uploaded files compressed-first, use deterministic event IDs per batch so restarts deduplicate safely, limit one active import per channel, and name the request body field with `"token"` avoided (`push_token_imports.py`) so session replay does not redact or leak uploads.
- `push_identity_verification` settings omit unchanged keys on integration reconnect (`pushIdentityVerification.ts`) so non-admin members can rotate credentials without tripping the admin-only policy gate or disabling verification.
