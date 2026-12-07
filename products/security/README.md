# Security

Access rules that the security hub owns.
This product pulls them, decides them in-process, and answers the hub's questions.

## How it works

- A Temporal schedule (`security-sync-access-rules`, general-purpose queue) pulls this region's snapshot every 5 minutes.
  The hub also asks for a pull right after every change (`/api/security/sync-now/`).
- The snapshot lives in Redis with no TTL. The trusted sync writer publishes its body, version and checksum atomically.
  Each process keeps a verified, indexed copy. Legacy decisions check the version, checksum and string body type every 30 seconds; strict decisions check before allowing each request. Unchanged metadata reuses that copy without transferring the body.
  Cold reads, changed metadata and sync ETag checks verify the body's checksum before strict use.
  When the hub is down, the last snapshot stays in force. When nothing is loaded, nobody is blocked and the login email code stays required.
- `facade.api.decide(subject, surface)` returns allow, block or exempt with the deciding rule.
  A posthog.com account is never blocked.
  A rule's scope picks the surfaces it decides. `all_access` covers `signup`, `app`, `account` and `ai_gateway`.
  `account` evaluates identity targets only and inherits the app enforcement setting. Background workers have no trusted end-user IP; network rules belong at the boundary that has one.
- The `security-access-enforcement` flag in PostHog's own project turns refusals on per surface.
  Its JSON payload maps each surface to a value, for example `{"signup": true, "app": false, "ai_gateway": false}`.
  Legacy callers refuse requests only when the surface value is a literal `true`.
  Any other value, a missing payload or an unreadable flag leaves those callers logging only.
  Turning the flag off stops legacy refusals. Strict callers still refuse a matching block when enforcement cannot be confirmed.
- Signup, login, sessions and the AI gateway call `facade.api.access_refused`.
  On an enforced surface, a block refuses the request, logs `security_access_refused` and counts `posthog_security_access_refusals_total`.
  Signup and app callers answer with the error code `access_blocked`.
  AI gateway callers answer in their own shape: OAuth authorization returns `access_denied`, the desktop token endpoint returns `reason: "blocked"`, and the wizard endpoints return a 403 with the AI gateway block message.
  On any other surface, a block logs `security_access_would_block`, counts `posthog_security_access_would_block_total` and refuses nobody.
  On the app surface, staff who impersonate a blocked account get through, and the match counts as a would-block.
  `posthog_security_access_decisions_total` counts every decision, so an empty would-block series still shows that the checks ran.
- Exemptions do not depend on the flag.
  `is_email_code_exempt` lets an account skip the emailed login code.
  `is_signup_risk_exempt` lets a signup skip the WorkOS Radar verdict.
- Existing `access_refused` callers fail open.
  A decision that raises refuses nobody, keeps the email code and the Radar verdict, and counts `posthog_security_access_decision_errors_total`.
- `access_refused_strict` raises `AccessPolicyUnavailable` if policy evaluation fails, the regional snapshot is missing or unverified, a rule affecting the requested surface is unreadable, or a matching block has no explicit enabled enforcement setting.
  An unreadable rule with a known scope only stops strict decisions on those surfaces. Unknown scopes, invalid or duplicate rule IDs, and checksum failures stop every strict surface. Cached reads check the requested surface each time; legacy callers keep using readable rules.
  The egress GitHub executor uses this path and returns 503 before dispatch or result release.
  Strict decisions recheck Redis metadata before dispatch and result release, including within the legacy memo window. A failed check refuses the request.
  Concurrent callers share the parsed index and serialize metadata reads. Strict callers wait up to one second for the refresh lock and use one-second Redis socket timeouts. Legacy callers wait up to their configured Redis socket and connection budget, then keep the last memo if the refresh is still running.
  Strict callers cache failures for 30 seconds from completion. Legacy callers keep their 30-second refresh schedule measured from the start of the read; a short strict read failure still permits a retry with the legacy Redis budget.
  Telemetry runs after publication and outside the refresh lock. Concurrent readers skip an already-running telemetry update. An incomplete update with the same version cannot discard a previously complete memo; strict callers refuse it until a valid update arrives.
  If only the stored body changes, a warm reader retains its verified copy; cold strict readers refuse it and sync requests a full replacement.
  The checksum trusts the regional writer and store. It does not authenticate coordinated changes to both body and metadata.
  It does not provide rollback protection independent of that store. Restored snapshots remain subject to hub confirmation expiry and the next sync.
  During rollout, missing or mismatched checksums remain unavailable to strict callers until a new sync writer republishes the rules. Legacy callers can still load a readable snapshot with a new version, including on cold start, so an old writer cannot empty their blocklist merely by leaving a stale checksum. Readers never create checksums from cached bytes.
  Sync still requests the full snapshot while any rule is unreadable, even when some strict surfaces remain available.
  Strict readers require a hub confirmation from the last 30 minutes, matching the existing stale-sync alert threshold (six scheduled pulls). The sync writer stores confirmation with the exact version and checksum. A 304 renews only that same revision; a delayed response cannot renew a replacement. Expiry is checked on every strict decision, including memo hits. Missing, malformed or more than five seconds future-dated confirmation data is unavailable. Legacy readers retain the last rules during a hub outage.
  Strict readers use that captured confirmation for sync-age telemetry, so updating the metric adds no Redis read after the policy check.
  Sync requests cache revalidation and deducts the response's cache age from confirmation time. Invalid or expired cache ages cannot refresh policy authority.
  The flag SDK does not expose source-confirmation freshness. Until it does, a matching block with disabled, shadow or unknown enforcement returns unavailable to strict callers; cached false is never permission. An enabled block is refused. This changes only the new strict contract; existing callers still honor shadow mode.
  Strict unavailability counts as a decision error, including a matching shadow rule. Use the `call_site` label to distinguish these refusals from legacy fail-open errors; disabling the flag does not restore strict access.
  Strict block matching keeps existing case-insensitive blocks and adds non-transitional UTS #46 ASCII matching on both rules and subjects, with an IDNA2003 fallback for labels accepted by Django but rejected by IDNA2008. It does not widen existing email-code or signup-risk exemptions, or change legacy matching. A look-alike staff domain does not gain staff protection through normalization.
  Mailbox validation accepts the lowercase expansion of `İ` by validating its original spelling, without changing the matching key.
- The AI gateway credential sweep (`posthog/tasks/wizard_blocklist.py`) runs every 10 minutes and revokes the gateway credentials that a blocked identity already holds.
  It does nothing while `ai_gateway` is not enforced.
  Access rules are the only source of AI gateway blocks.
- To drop the emailed login code for every account during an email outage, add an `everyone` rule with scope `email_code` at the hub.
  Give it an expiry. The Redis switch it replaces capped itself at 7 days; a rule without `expiresAt` stays in force until somebody revokes it.
  It applies on the next pull plus the memo window, so allow about 6 minutes.

## Hub endpoints

`/api/security/{resolve,count-accounts,org-member-count,posthog-membership,sync-now}/`.
They are public because the hub runs outside the cluster.
A scoped HS256 token (`posthog:security_hub:internal`) pinned to this region and one operation is the only gate.
All five routes share one limit of 100 requests per minute.

## Settings

| Setting                             | Purpose                                                                               |
| ----------------------------------- | ------------------------------------------------------------------------------------- |
| `SECURITY_HUB_URL`                  | the hub's base URL; unset → no sync                                                   |
| `SECURITY_HUB_REGION`               | this region's id at the hub (`us`, `eu`)                                              |
| `SECURITY_HUB_INBOUND_JWT_SECRETS`  | verifies the hub's tokens; same value as the hub's `REGION_<ID>_OUTBOUND_JWT_SECRETS` |
| `SECURITY_HUB_OUTBOUND_JWT_SECRETS` | signs snapshot requests; same value as the hub's `REGION_<ID>_INBOUND_JWT_SECRETS`    |

Every value is unique per environment and region. Both secrets are comma-separated, newest first.

## Matching contract

`backend/tests/fixtures/access-rules.json` copies the hub's `test-vectors/access-rules.json`.
Change the hub's copy first, then copy it here, and keep both test suites passing.

## Alerts

Alert when `time() - posthog_security_access_rules_last_sync_timestamp_seconds` exceeds 30 minutes, and when `posthog_security_access_decision_errors_total` rises.
Every process that calls `current_snapshot()` refreshes both gauges from shared Redis state during metadata reads. Legacy calls check every 30 seconds; strict calls check before allowing each request. This keeps the alert accurate on any pod, including one that has never run a sync itself.
