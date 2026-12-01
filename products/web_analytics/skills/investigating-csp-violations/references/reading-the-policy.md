# Read the policy that blocked

`$csp_original_policy` holds the header a browser saw when it blocked the request. It is the fastest way to learn what the policy says.
It is also sent by the browser to a public endpoint, so it is a lead. Check it against the code that sets the header before you quote it as current.

## The query

Scope it to the one blocked domain and directive you are looking at:

```sql
SELECT
    domain(JSONExtractString(properties, '$csp_document_url')) AS doc_host,
    -- most recent, not most frequent: after a policy change the old header still holds most of the volume
    argMax(replaceRegexpAll(JSONExtractString(properties, '$csp_original_policy'), '\'nonce-[^\']+\'', '\'nonce-N\''), timestamp) AS latest_policy,
    max(timestamp) AS latest_seen,
    uniq(replaceRegexpAll(JSONExtractString(properties, '$csp_original_policy'), '\'nonce-[^\']+\'', '\'nonce-N\'')) AS distinct_policies,
    countIf(JSONExtractString(properties, '$csp_original_policy') = '') AS missing_policy,
    count() AS occurrences,
    uniq(person_id) AS distinct_users
FROM events
WHERE event = '$csp_violation'
  AND timestamp > now() - INTERVAL 7 DAY
  AND JSONExtractString(properties, '$csp_effective_directive') = 'connect-src'      -- the directive you are looking at
  AND domain(JSONExtractString(properties, '$csp_blocked_url')) = 'cdn.example.com'  -- the blocked domain
GROUP BY doc_host
ORDER BY occurrences DESC
LIMIT 30
```

- **The nonce is replaced, inside the quoted source only.** A CSP nonce is always `'nonce-…'` in single quotes. Without the replacement every page load has its own policy text and the grouping tells you nothing. A looser match would also rewrite a host such as `https://nonce-cdn.example.com`.
- **The header can be missing.** `original-policy` is optional in a report. `missing_policy` counts the reports without one. When it is missing for all of them, use the other evidence.
- **`distinct_policies` above 1 means the header changed in the window.** Give `latest_seen` with the policy, and never compare against a header that is no longer served.

## Compare with the policy in code

Anyone with the project's token can choose the header that a report carries. So the code that sets the header is the source of truth.
Find where the team sets `Content-Security-Policy` (a headers config, a server middleware, a CDN rule) and read it there. Ask the user where it lives when you cannot find it.

| Code against reports                          | What it means                                                | What to say                                                                |
| --------------------------------------------- | ------------------------------------------------------------ | -------------------------------------------------------------------------- |
| They agree                                    | The shipped policy has the gap                               | Give the change against the code                                           |
| The code already allows the blocked host      | The fix exists and is not deployed everywhere yet            | It is deploy lag, not a policy gap. Name the change that added the host    |
| Reports show a header the code cannot produce | A proxy or another deployment sets it, or reports are forged | There is no change to make in this code. Say who sets the header, if known |
| No policy in the code, and the reports agree  | The header is set somewhere else                             | Keep looking before you propose anything                                   |

The second row matters most. Reading only the reports, you would propose a fix that was made weeks ago and is waiting for a deploy.

When you cannot read the code, quote the reported header, say it is what browsers reported as of `latest_seen` and that it is unverified, and make checking the live header the first step.

## What the header changes about the fix

- **The fix is often not in the directive that fired.** A `connect-src` report can come from a policy with no `connect-src`, where `default-src` does the blocking. The change adds a directive instead of extending one.
- **One header explains several blocks.** A directive set to `'none'`, a directive without `'self'`, or a host allowed for one directive and not another. One corrected header fixes them together, so say which other blocked domains the same change clears.
- **The same header on unrelated hosts** suggests they share one template. Confirm that in code too, because forged reports can agree with each other.
