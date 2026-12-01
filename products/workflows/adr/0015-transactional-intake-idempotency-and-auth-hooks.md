# Decouple transactional email and webhook intake via MSK topics, keyed UUIDv5 idempotency, and sealed payloads

Status: Accepted | Date: 2026-12-01

## Context

Transactional email sends (including Supabase Auth email hooks and code-driven sends) and workflow webhook triggers require low-latency HTTP acceptance, strict at-most-once idempotency under client retries, protection of sensitive auth tokens at rest in Kafka and Postgres, and isolation so webhook spikes cannot delay transactional login emails.

## Decision

1. **Dedicated MSK intake topics and isolated consumers (`nodejs/src/cdp/intake/`, `cdp-intake.consumer.ts`)**:
   - Accepted transactional email sends and workflow webhook runs produce to separate MSK intake topics (`CDP_INTAKE_MSK_TRANSACTIONAL_EMAIL_OUTPUT` and `CDP_INTAKE_MSK_WORKFLOW_WEBHOOK_OUTPUT`, falling back to Cyclotron brokers in local/hobby setups with minimal linger and bounded delivery timeout matching HTTP ack deadlines).
   - Each topic runs its own `CdpIntakeConsumer` deployment with `auto.offset.reset=earliest` (so a new group never skips accepted runs produced before assignment) so webhook backlogs never stall transactional email intake.
   - `cdp-intake.consumer.ts` commits offsets only after Postgres claims, job inserts, lifecycle rows, and dead-letter records all resolve; failing dead-letter drains retry in-process instead of crashing the main consumer loop.
2. **Keyed UUIDv5 idempotency and HMAC request fingerprints (`run-intake.ts`, `intake-batch.ts`, `message.ts`)**:
   - Keyed sends derive a deterministic run ID via keyed UUIDv5 (fixed namespace and encoding, never changed so retries inside the claim window always map to the same ID) paired with an HMAC request fingerprint (with dual-key rotation support) so a reused idempotency key with a different payload is rejected as a mismatch while an identical retry replays the cached receipt.
   - Keyless runs claim on their own random run ID as both key and fingerprint so Kafka redeliveries remain idempotent.
   - Lookups on the HTTP path use a tight timeout and fail open to the consumer, which enforces the authoritative transactional claim in Postgres.
   - Validation enforces Cyclotron column bounds, iterative nesting depth caps, and the 2 MB Kafka record limit before produce so un-insertable payloads never poison a consumer batch.
3. **Sealed payloads at rest (`shared.ts`, `intake-producer.ts`, `types.ts`)**:
   - When `CDP_SEALED_STATE_KEYS` is configured with at least one non-empty key, transactional sends Fernet-encrypt their content fields (`seal` / `sealInvocation`) before writing to Kafka or `cyclotron_jobs` (including worker reschedules), and webhook runs targeting sensitive steps seal on initial intake (`sealIntakeRun`) before writing to Kafka (`shared.ts`, `intake-producer.ts`). The setting is read at boot rather than from a feature flag so a flag outage cannot fail open into plaintext. Note two boundaries: (1) if `CDP_SEALED_STATE_KEYS` is unset or empty, `sealing` evaluates to `false` (and `IntakeProducer` defaults to an identity `seal` function unless wired with the boot-time sealer), so invocations serialize unsealed; production deployments handling sensitive payloads must configure `CDP_SEALED_STATE_KEYS`; (2) worker dequeue opens sealed state and reschedules via the transactional-event-only `seal` helper, so webhook sealing applies to initial intake rather than rescheduled `cyclotron_jobs` writes.
   - If a stored token fails decryption, the state marks itself unopenable and refuses to execute rather than running with partial plaintext.
4. **Supabase Auth Email Hook contract (`products/workflows/frontend/SupabaseAuthEmails/`, backend auth hook views)**:
   - Incoming hooks verify Standard Webhooks signatures, require every mapped auth email type to point at a `sensitive` transactional template (keeping OTP codes and reset links out of stored assets and logs), and return HTTP 200 with structured error payloads where Supabase's hook contract requires it.

## Consequences

- `cdp-intake.consumer.ts` inserts runs without loading the workflow row (a disabled workflow or deleted team is refused by the worker at execution time), keeping intake throughput independent of Django/workflow metadata lookups.
- Transactional sends carry their HTTP acceptance timestamp (`send.acceptedAt`) inside invocation state through Kafka, Cyclotron, and retries so end-to-end delivery latency measures from caller acceptance.
- Changing the UUIDv5 namespace, key encoding, or canonical fingerprint fields is a breaking change for in-flight idempotency windows and requires dual-verification during rollout.
