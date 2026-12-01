---
name: investigating-csp-violations
metadata:
  audience: customer
description: 'Investigates Content Security Policy (CSP) violation reports that a site sends to PostHog as `$csp_violation` events: which blocked domain is new, which block affects many users, which page started to break after a deploy, and whether the fix is a policy change, a vendor to remove, or a possible injected script. Use when the user asks "what is our CSP blocking?", "why is this script / font / request blocked?", "is this blocked domain safe to allow?", "can we turn CSP enforcement on?", "did a deploy break our CSP?", or wants CSP reports grouped and explained. Covers reach against raw count, the queries for each pattern, reading the reported policy header, browser extension noise, and why a violation report is never proof that a domain is safe to allow.'
---

# Investigating CSP violations

A Content Security Policy tells the browser which domains a page may load scripts, styles, images, and requests from.
When something breaks the rule, the browser sends a report. PostHog stores each one as a `$csp_violation` event (set up under Settings, CSP reporting).

This skill covers how to group those reports, tell a real problem from noise, and decide what kind of fix it is.

## Three things to hold

1. **Reach matters more than count.** One person with a browser extension can send thousands of reports. Judge a blocked domain by how many different users and pages it affects.
2. **`disposition` says whether anything broke.** `enforce` means the browser blocked the request, so something on the page did not work. `report` (report-only) means the request went through and the browser only reported it. Older reports can have no value.
3. **A report is not proof.** The report endpoint is public. Anyone with the project's token can send crafted reports, with any blocked domain and any policy text, from as many fake users as they like. Never treat a report as evidence that a domain is safe to allow.

## Check that reports arrive

```sql
SELECT count() AS reports_7d, uniq(person_id) AS users_7d, max(timestamp) AS last_seen
FROM events
WHERE event = '$csp_violation'
  AND timestamp > now() - INTERVAL 7 DAY
```

Zero rows means the site sends no CSP reports to this project.
`read-data-schema` (`kind: event_properties`, `event_name: '$csp_violation'`) lists the `$csp_*` properties the project has.

## Find a newly blocked domain

A domain that first appeared in the last 24 hours and affects several users:

```sql
SELECT
    domain(JSONExtractString(properties, '$csp_blocked_url')) AS blocked_domain,
    count() AS occurrences,
    uniq(person_id) AS distinct_users,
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
   AND blocked_domain != ''   -- inline, eval and extension reports have a blocked URL but no domain
ORDER BY occurrences DESC
LIMIT 20
```

Every blocked domain fits one of three explanations. Say which one, and say so when you cannot tell:

1. **The policy needs widening.** A new CDN, analytics provider, or marketing tag that the team added and did not add to the policy.
2. **A vendor to remove.** An old SDK or a pixel from a vendor the team no longer uses, still loaded from somewhere.
3. **A possible injected script.** A domain nobody recognizes, mostly on `script-src`, on a few high-traffic pages, with a `$csp_source_file` that points at the team's own bundle.

For the third one the policy is doing its job. The action is to keep enforcement on and find where the script comes from. Never suggest allowing the domain.

## Find a block that has been there a while

The query above only finds new domains. A policy that has blocked a real endpoint for weeks never shows there, and its steady volume looks normal.
List the blocked domains with broad reach over 7 days, enforced ones first:

```sql
SELECT
    JSONExtractString(properties, '$csp_disposition') AS disposition,
    JSONExtractString(properties, '$csp_effective_directive') AS directive,
    domain(JSONExtractString(properties, '$csp_blocked_url')) AS blocked_domain,
    count() AS occurrences_7d,
    uniq(person_id) AS distinct_users,
    uniq(JSONExtractString(properties, '$csp_document_url')) AS distinct_documents
FROM events
WHERE event = '$csp_violation'
  AND timestamp > now() - INTERVAL 7 DAY
  AND JSONExtractString(properties, '$csp_blocked_url') != ''
GROUP BY disposition, directive, blocked_domain
HAVING distinct_users >= 100
   AND blocked_domain != ''
ORDER BY (disposition = 'enforce') DESC, distinct_users DESC
LIMIT 30
```

- **Enforced, with broad reach.** Those users are blocked now. It matters most on `script-src` and `connect-src`, which break behavior and not only styling.
- **The team's own domain is blocked** (their CDN, their status page, a proxy they run). The policy is missing one of their own hosts.
- **Third party, report-only, stable.** Nothing is broken. It is input for turning enforcement on later.

## Other patterns

- **One directive jumps.** Group by `$csp_effective_directive`. A directive at three times its earlier 7-day level or more, across several pages, usually follows a deploy. Compare the time with `advanced-activity-logs-list`.
- **One page starts to report.** Group by `$csp_document_url`. A page with no reports in the earlier 7 days and a burst in the last 24 hours got a new script tag or inline style that the policy does not allow. It matters most on pages such as checkout, signup, and login.
- **Enforcement was turned on.** Group by `$csp_disposition`. `enforce` rising while report-only falls means the team switched. Check whether an important page now has enforced blocks.

`script-src` violations matter most for security. `img-src` and `style-src` are more often a vendor or a CDN that changed.

## Read the policy before you propose a change

`$csp_original_policy` holds the policy header the browser saw. It tells you which directive did the blocking, and that is often not the directive named in the report: a page with no `connect-src` is blocked by `default-src`.
[`references/reading-the-policy.md`](references/reading-the-policy.md) has the query, how to compare the reported header with the policy in the team's code, and what each difference means.

The reported header is sent by the browser, so it is a lead and not the deployed configuration. Check it against the code that sets the header before you quote it as current.

## Before you say "allow this domain"

Allowing a domain is the one change here that can make the site less safe. Recommend it only when both are true:

- **The domain is one the team intends to use.** They confirm it, it is their own host, or it is in their documentation. How many users reported it does not count, because reports can be forged.
- **The policy you would change is the one in their code**, not only the header a report carried.

When either is missing, give what you found, say what is unverified, and leave the decision to the person who owns the policy.

## Ways to improve the policy

- **Ready to enforce.** For a directive in report-only, a long window (about 30 days) where every blocked domain is either one the team uses or has almost no reach means that directive can be enforced. Give the domains to add and how many users and pages enforcement would have affected.
- **Inline script debt.** The queries above drop reports with no blocked domain. Run one pass without that filter on the team's own pages: steady `unsafe-inline` or `eval` reports with broad reach name the routes to move to nonces or hashes.
- **Noise.** When most of the volume can never be acted on (browser extensions, other people's deployments of the team's product), say how much, so the team can narrow what they collect.

## What is not a finding

- **One user, one page.** High count with five or fewer users is almost always a browser extension or a bot.
- **Extension and browser schemes.** `chrome-extension://`, `moz-extension://`, `safari-extension://`, `about:`, `data:`. The team cannot fix these.
- **Scripts injected by privacy browsers**, translation tools, and password managers.
- **Report-only reports with nothing new.** The team is collecting them on purpose.
- **A page the team does not operate.** A project can receive reports from someone else's deployment. The reader cannot change that policy, so say whose it is.

## What to tell the user

- the blocked domain, the directive, and the pages
- how many different users, and over what period
- whether it is enforced or report-only
- which of the three explanations fits, or that you cannot tell
- the directive that did the blocking, from the policy header, and whether you checked the header against their code
- the next step: add the host to a named directive, remove the caller, or trace the script and keep enforcement on

## Tools

- `execute-sql` against `events` with `event = '$csp_violation'`. Group by `domain($csp_blocked_url)`, `$csp_effective_directive`, `$csp_document_url`, `$csp_source_file`, `$csp_disposition`, or `$csp_original_policy`.
- `read-data-schema`: the `$csp_*` properties and sample values.
- `advanced-activity-logs-list`: what the project changed near the time a burst started.
