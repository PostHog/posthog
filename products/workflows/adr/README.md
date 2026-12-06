# Workflows, Messaging, and CDP Architecture Decision Records

Durable architectural decisions across `products/workflows/`, `products/messaging/`, and `nodejs/src/cdp/`.
Line-level invariants and cross-file contracts that are too local for a full ADR live in [INVARIANTS.md](INVARIANTS.md).

## Index

| ADR                                                                      | Decision                                                                                                              |
| ------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------- |
| [0001](0001-hogflow-secret-encryption-and-masking.md)                    | Split workflow secret inputs into Fernet-encrypted columns and signed queue references                                |
| [0002](0002-hogflow-draft-live-separation-and-optimistic-concurrency.md) | Stage active workflow edits as full draft snapshots with optimistic concurrency and confirm tokens                    |
| [0003](0003-scoped-service-jwts-and-internal-async-calls.md)             | Authenticate Node-to-Django and Django-to-CDP calls with per-purpose HS256 JWTs and inline async budgets              |
| [0004](0004-cyclotron-v2-fair-dequeue-poison-recovery-and-sweeps.md)     | Order Cyclotron v2 queues by priority class and team interleave, with durable poison-pill recovery and trickle sweeps |
| [0005](0005-kafka-dead-letter-poison-guard-and-replay.md)                | Park unattributed CDP Kafka failures with source-scoped replay headers, batch circuit breakers, and crash guards      |
| [0006](0006-email-send-choke-point-suppression-and-trust-tiers.md)       | Enforce email suppression, kill switches, consent, frequency caps, and trust tiers through one send choke point       |
| [0007](0007-email-tracking-signed-codes-and-sensitive-templates.md)      | Track production email engagement via SES configuration sets, signed MIME codes, and sensitive-template redaction     |
| [0008](0008-replacingmergetree-lifecycle-and-email-status-tables.md)     | Collapse invocation lifecycle, email status, and asset tables on auxiliary ClickHouse with monotonic versions         |
| [0009](0009-cohort-membership-versioned-writes-and-watermark-sweeper.md) | Delete stale realtime cohort members via two-flag versioned writes and a watermark-gated sweeper                      |
| [0010](0010-wait-subscription-matcher-and-conversion-watchers.md)        | Wake parked workflow waits from live streams and count conversions on standalone watchers                             |
| [0011](0011-provider-imports-and-template-conversion.md)                 | Run provider migrations in Temporal with opt-outs before contacts and linear-time template conversion                 |
| [0012](0012-email-document-editor-and-unlayer-compatibility.md)          | Mirror Unlayer's adapter in the TipTap email editor with rendered-HTML drift guards and sandboxed previews            |
| [0013](0013-push-notification-fanout-and-apns-token-caching.md)          | Fan out push sends in Node with encrypted per-device tokens and signing-key-hashed Valkey APNs caches                 |
| [0014](0014-cdp-self-loop-guard-webhook-signing-and-liquid-budgets.md)   | Guard self-capture loops, sign outbound webhooks at fetch time, and enforce per-invocation Liquid budgets             |
| [0015](0015-transactional-intake-idempotency-and-auth-hooks.md)          | Decouple transactional email and webhook intake via MSK topics, keyed UUIDv5 idempotency, and sealed payloads         |
| [0016](0016-rust-hogvm-execution-and-valkey-dual-store-migration.md)     | Run Hog transformations on the Rust addon with strict Node fallback and migrate Redis to Valkey via dual-store        |

## When to add an entry

- Add a new numbered ADR (`NNNN-short-claim.md`) when introducing or changing a cross-file design boundary, failure mode, security invariant, or storage/queue contract.
- Add a bullet to [INVARIANTS.md](INVARIANTS.md) when documenting a single-file or cross-file contract that future edits must preserve (for example a shared regex grammar, a Postgres lock order, or a ClickHouse partition rule).
- Do not re-add explanatory prose comments to source files in `products/workflows/`, `products/messaging/`, or `nodejs/src/cdp/`. See `.agents/skills/delete-comment/SKILL.md`.
