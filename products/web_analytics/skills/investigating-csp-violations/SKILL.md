---
name: investigating-csp-violations
metadata:
  audience: customer
description: 'Investigates Content Security Policy (CSP) violation reports that a site sends to PostHog as `$csp_violation` events: which blocked domain is new, which block affects many users, which page started to break after a deploy, and whether the fix is a policy change, a vendor to remove, or a possible injected script. Use when the user asks "what is our CSP blocking?", "why is this script / font / request blocked?", "is this blocked domain safe to allow?", "can we turn CSP enforcement on?", "did a deploy break our CSP?", or wants CSP reports grouped and explained. Covers reach against raw count, the queries for each pattern, reading the reported policy header, browser extension noise, and why a violation report is never proof that a domain is safe to allow.'
---

# Investigating CSP violations

A Content Security Policy tells the browser which domains a page may load scripts, styles, images, and requests from. When something breaks the rule, the browser sends a report, and PostHog stores each one as a `$csp_violation` event (set up under Settings, CSP reporting). The stored `$csp_disposition` values are `enforce` and `report` (report-only).

This skill covers how to spot meaningful changes in this team's `$csp_violation` event stream — fresh blocked-URL domains, per-directive bursts, deploy-correlated page regressions, suspicious third-party scripts — and report only a cluster that clears the bar.

CSP violations are unusual on the noise/signal spectrum: a single user with a misbehaving browser extension can pollute thousands of reports, while a genuine script compromise might surface as five carefully crafted requests from a fresh domain. **Reach (distinct users + distinct documents) matters more than raw count**, and measuring users needs the check in "Count people, not reports". Internalize that shape.

## Check that reports arrive

```sql
SELECT count() AS reports_7d,
       uniq(distinct_id) AS distinct_ids_7d,
       uniq(properties.$ip) AS ips_7d,
       countIf(properties.$csp_csp_sampled IS NOT NULL) AS sampled_reports,
       max(timestamp) AS last_seen
FROM events
WHERE event = '$csp_violation'
  AND timestamp > now() - INTERVAL 7 DAY
```

Zero rows means the site sends no CSP reports to this project.

### Count people, not reports

A browser sends a CSP report without any PostHog identity. Unless the team adds `distinct_id` to the report URL (an option in the CSP reporting settings), PostHog gives every report a new random `distinct_id`. Then `uniq(person_id)` counts reports, not people: one extension that sends 1,000 reports looks like 1,000 users.

Read the arrival query before you measure reach:

- **`distinct_ids_7d` close to `reports_7d`**: the IDs are random. The queries below use `uniq(properties.$ip)` as `distinct_users`, which is the best estimate of how many browsers reported. An office or mobile network shares one address, so it undercounts.
- **`distinct_ids_7d` well below `reports_7d`**: the report URL carries a real `distinct_id`. Swap `uniq(properties.$ip)` for `uniq(person_id)` in the queries below.
- **`ips_7d` is 0**: the project discards IP addresses, and with random IDs there is no per-user reach. Use `distinct_documents` as the only reach measure, and say so in what you report.

To get real per-user reach, the team can add `distinct_id` to the report URL.

If `sampled_reports` is above 0, the report URL carries a `sample_rate` and PostHog dropped part of the reports, so counts are a sample. Compare counts with each other, not with traffic.

### Profile shape — count vs distinct_users

| Pattern                                                 | What it usually means                                            |
| ------------------------------------------------------- | ---------------------------------------------------------------- |
| Both `count` and `distinct_users` spike in 24h          | Fresh broad-impact CSP regression — deploy missed an allowlist   |
| `recent_24h_count / count` ≫ `1/7`, users also spike    | Today's burst is unusually broad — investigate first             |
| `count` very high, `distinct_users` very low (≤ 5)      | Single user / bot / browser extension — usually skip             |
| `count` ~ `distinct_users` for one blocked URL          | Per-pageload violation hitting every visitor — broken policy     |
| Steady high `count` across many users + many directives | Mature CSP policy in `report-only` mode — high baseline expected |
| Steady high reach on one `enforce` / first-party domain | **Standing block** — live breakage even with no fresh burst      |
| `count` and `distinct_users` both quiet                 | Nothing fresh today                                              |

## Explore

Patterns to watch — starting points, not a checklist. Group violations along four dimensions and look for clusters worth a finding.

#### Fresh blocked-URL domain

The single highest-value CSP pattern. Group by `domain(properties.$csp_blocked_url)` over the last 24–48h. A domain with `first_seen` inside the window, ≥ 10 distinct pageviews, and not a domain the team already vetted, is the strongest signal.

```sql
SELECT
    domain(JSONExtractString(properties, '$csp_blocked_url')) AS blocked_domain,
    count() AS occurrences,
    uniq(properties.$ip) AS distinct_users,
    uniq(JSONExtractString(properties, '$csp_document_url')) AS distinct_documents,
    min(timestamp) AS first_seen,
    max(timestamp) AS last_seen,
    arraySlice(groupArray(DISTINCT JSONExtractString(properties, '$csp_effective_directive')), 1, 5) AS directives
FROM events
WHERE event = '$csp_violation'
  AND timestamp > now() - INTERVAL 48 HOUR
  AND JSONExtractString(properties, '$csp_blocked_url') != ''
GROUP BY blocked_domain
HAVING first_seen > now() - INTERVAL 24 HOUR
   AND distinct_users >= 10
   AND blocked_domain != ''   -- drop inline/eval/extension reports ('unsafe-inline' etc.): non-empty URL but no domain
ORDER BY occurrences DESC
LIMIT 20
```

Three lenses for triage — every blocked-URL finding should name which one fits:

1. **Legitimate — CSP policy needs widening.** New CDN, new analytics provider, new marketing tag the team rolled out and forgot to add to the allowlist.
2. **Compromised — injected or third-party script indicating a security incident.** Fresh domain nobody recognizes, especially script-src violations on a small number of high-traffic pages, especially with `disposition=enforce` and a `source_file` that points at the team's own JS bundle.
3. **Third-party drift — vendor script the team should remove.** Old analytics SDK still loaded from a deprecated bundle, ad pixel from a churned vendor, etc.

Report a domain only when one of these lenses fits with high confidence. If you're genuinely unsure which of the three it is, say so.

#### Standing enforced / first-party block (no freshness required)

The fresh-domain query above only fires for domains that **first appeared in the last 24h** (`first_seen > now() - INTERVAL 24 HOUR`). A policy that has been enforce-blocking a real endpoint for weeks never trips it, and its steady volume reads as "baseline" and closes out — so a high-reach, actively-enforced block can sit invisible indefinitely. This is the biggest blind spot. Two **standing** patterns deserve a finding even with zero freshness, because they are breaking functionality for real users _right now_:

1. **High-reach enforced block.** A `disposition=enforce` blocked domain with broad reach (many distinct users _and_ documents) is not baseline noise — it is a live, enforced block degrading those users. Surface it regardless of when it first appeared.
2. **First-party / own-infra block.** A blocked domain that is the team's own surface (the blocked host equals or is a subdomain of a `$csp_document_url` host, or a known first-party domain) with high reach is an allowlist gap in the team's _own_ policy — a near-certain "widen the policy" fix.

```sql
SELECT
    JSONExtractString(properties, '$csp_disposition') AS disposition,
    JSONExtractString(properties, '$csp_effective_directive') AS directive,
    domain(JSONExtractString(properties, '$csp_blocked_url')) AS blocked_domain,
    count() AS occurrences_7d,
    uniq(properties.$ip) AS distinct_users,
    uniq(JSONExtractString(properties, '$csp_document_url')) AS distinct_documents
FROM events
WHERE event = '$csp_violation'
  AND timestamp > now() - INTERVAL 7 DAY
  AND JSONExtractString(properties, '$csp_blocked_url') != ''
GROUP BY disposition, directive, blocked_domain
HAVING distinct_users >= 100          -- broad reach, not a single user / extension
   AND blocked_domain != ''           -- exclude inline/eval/extension noise so named domains fill the limit
ORDER BY (disposition = 'enforce') DESC, distinct_users DESC
LIMIT 30
```

Triage:

- **Enforce + high reach** → these users are actively blocked. Highest priority when the directive is `script-src` / `connect-src` (breaks behaviour, not just styling).
- **First-party blocked domain** (own CDN, status page, replay proxy, internal endpoint) → a policy allowlist gap: add `{domain}` to `{directive}`.
- **Third-party, report-only, high reach but stable** → report-only refinement case, not breakage, unless it's a fresh domain (that's the fresh-domain path above).

The `blocked_domain != ''` filter already drops the giant inline / `eval` / `unsafe-inline` and browser-extension clusters (non-empty `$csp_blocked_url`, empty `domain()`) — the baseline noise this surface always carries — so the limit is spent on the reach that matters: **named** domains.

#### Reconstruct the policy that blocked

`$csp_original_policy` carries the header a browser saw when it blocked the request. [`references/reading-the-policy.md`](references/reading-the-policy.md) has the query, how to check the header against the code that emits it, and what the header changes about the fix. Read it before you propose any policy change.

#### Per-directive burst

Group by `properties.$csp_effective_directive`. A directive whose recent 24h count is materially above its 7d-prior baseline (≥ 3×) with reach across multiple documents is a strong "policy regression after deploy" signal. Pair with `advanced-activity-logs-list` filtered to the last 24–48h — a deploy or hog-flow change correlating to the burst timestamp is the clean cross-source convergence.

Top directives to expect (rough share-of-violations on a typical SPA): `script-src`, `script-src-elem`, `img-src`, `style-src`, `connect-src`, `frame-src`. `script-src` violations are weighted highest for security relevance; `img-src` and `style-src` more often indicate vendor / CDN drift.

#### Document-scoped regression

Group by `properties.$csp_document_url`. A document with no violations in the 7d-prior window and a sudden burst in the recent 24h is almost always a deploy regression on that route — a new script tag or inline style that the existing policy doesn't allow. High-value finding when the document is a critical funnel page (`/checkout`, `/signup`, `/login`).

#### Stuck loop / single-user noise

`count` very high but `distinct_users` ≤ 5 over the recent window. Almost always a single user with a misbehaving browser extension, or a bot probing the page. Skip it.

Common skippable patterns:

- `chrome-extension://` / `moz-extension://` / `safari-extension://` blocked URLs
- Brave / DuckDuckGo / privacy-browser injected scripts
- `about:blank`, `data:` URIs from translation tooling or password managers

#### Disposition shift

Group by `properties.$csp_disposition`. A team running `report-only` for a long time and then flipping to `enforce` will see violations turn into actual blocks. If the count for `disposition='enforce'` rises sharply (the last 24h materially above baseline) while `report` shows a corresponding fall, the team has flipped enforcement. Report it only if a critical page is suddenly seeing enforced blocks.

### Policy improvement (advisory lenses)

The regression lenses above answer "did something change?". These three answer "could the policy be better?" — proactive findings, to raise sparingly. They matter most for teams parked in `report-only`: the point of collecting violation reports is to eventually enforce, and these reports are the path there.

#### Enforcement readiness

The highest-value advisory report. For a directive running `report-only`, when a long window (~30 days) shows a closed set of blocked domains — every domain either vetted or negligible-reach — the team can flip that directive to `enforce`. Give the exact policy delta (the allowlist additions required) and the measured blast radius: the distinct users and documents that would have been affected in the window had enforcement been on. Pull the current header the same way as any other policy-widen report, disposition filtered to `report` — the delta still needs a corroborated base. A directive is _not_ ready while fresh unvetted domains keep appearing.

#### Inline-script debt

The regression queries drop empty-domain violations (`blocked_domain != ''`) as baseline noise — correct for triage, but it makes standing `unsafe-inline` / `eval` debt invisible. Periodically run a pass without that filter, scoped to the team's own documents: sustained inline/eval violation volume with broad reach is policy debt: name the top routes as nonce/hash migration candidates. The same lens covers overly-wide wildcards or missing directives when the violation shape reveals them.

#### Reporting noise budget

When a large share of the team's `$csp_violation` volume is structurally non-actionable — session-replay playback of third-party origins, self-hosted instances reporting against their own policies, browser-extension schemes — quantify it and recommend how to scope the reporting endpoint or filter at ingestion, with the events/day saved.

## Before you propose a widen

**The blocked domain itself** must be confirmed an _intended_ dependency: the team says so, their documentation names it, or it is first-party / own-infra (the blocked host is the team's own surface).
Reach never confirms it. The CSP report endpoint is public: anyone holding the project token can post crafted `$csp_violation` payloads and vary `distinct_id` until a domain they own clears the reach gates. Widening `script-src` or `connect-src` on that evidence hands an attacker the allowlist entry they wanted.
**The other two lenses never get a directive delta.** For a suspected compromise the safe action is to _keep_ enforcement and remove or trace the injected source, so hand off the source file, the affected documents, and containment — proposing an allowlist addition there would allowlist the attack. For vendor drift the action is removing the caller, so hand off where the script is still loaded from. Neither needs a policy widen.

**Check whose page it is.** Violations name the _document's_ deployment, and a project can receive reports from deployments its readers do not operate (self-hosted instances of the team's product, staging clones, third-party embedders).
When the affected document hosts sit outside the surfaces this team runs, the reader cannot change that policy — say whose it is, and never ask them to change it.

## What is not a finding

- **Single user, single document, single fingerprint** — almost always a personal browser extension or a niche client. Low `count` AND `distinct_users` ≤ 2.
- **Blocked URL scheme is `chrome-extension://` / `moz-extension://` / `about:` / `data:`** — browser-side, not server-side; team can't fix.
- **`disposition=report` (report-only) with no enforcement signal** — the team is deliberately collecting violations to refine policy. Raise a regression only when reach / freshness / domain novelty is exceptional. (Report-only data is still the input for enforcement readiness — see Policy improvement.)

## Tools

- `execute-sql` against `events` (filtered to `event = '$csp_violation'`) — primary drill-down. Group by `domain($csp_blocked_url)`, `$csp_effective_directive`, `$csp_document_url`, `$csp_source_file`, and `$csp_original_policy` (nonces normalized out). The full property list is in `posthog/api/csp.py`.
- `read-data-schema` (`kind: event_properties`, `event_name: '$csp_violation'`) — discover the team's actual `$csp_*` property surface and sample values.
- `advanced-activity-logs-list` — pair burst timestamps with recent deploys or feature-flag changes for cross-source convergence. It needs the audit logs feature on the organization's plan. Without it, ask the user when they deployed, or check the project's annotations.
