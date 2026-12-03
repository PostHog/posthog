# Reconstruct the policy that blocked

`$csp_original_policy` carries the header a browser saw when it blocked the request — the fastest way to learn what the policy actually says, and the difference between a report that names a problem and one that names a change.
It is also client-reported data from a public endpoint, so it is a lead, not the deployed configuration. Read it, then check it against the code that emits it before you quote it as current.

Scope the read to the cluster you are about to report, not the whole team:

```sql
SELECT
    domain(JSONExtractString(properties, '$csp_document_url')) AS doc_host,
    -- most recent, not most frequent: a mid-window policy change leaves the retired header holding the volume
    argMax(replaceRegexpAll(JSONExtractString(properties, '$csp_original_policy'), '\'nonce-[^\']+\'', '\'nonce-N\''), timestamp) AS latest_policy,
    max(timestamp) AS latest_seen,
    uniq(replaceRegexpAll(JSONExtractString(properties, '$csp_original_policy'), '\'nonce-[^\']+\'', '\'nonce-N\'')) AS distinct_policies,
    countIf(JSONExtractString(properties, '$csp_original_policy') = '') AS missing_policy,
    count() AS occurrences,
    uniq(properties.$ip) AS distinct_users  -- or uniq(person_id); see "Count people, not reports" in SKILL.md
FROM events
WHERE event = '$csp_violation'
  AND timestamp > now() - INTERVAL 7 DAY
  AND JSONExtractString(properties, '$csp_effective_directive') = 'connect-src'      -- the candidate's directive
  AND domain(JSONExtractString(properties, '$csp_blocked_url')) = 'cdn.example.com'  -- the candidate's domain
GROUP BY doc_host
ORDER BY occurrences DESC
LIMIT 30
```

Three things the query is shaped around:

- **Normalize the nonce, but only inside the quoted source expression.** A CSP nonce is always `'nonce-…'` in single quotes; an unanchored `nonce-` match also rewrites a host like `https://nonce-cdn.example.com`, corrupting the header you quote and merging policies that differ. With no normalization at all, every pageload is its own policy and the grouping tells you nothing.
- **`$csp_original_policy` can be absent.** `original-policy` is optional in a report payload and the endpoint stores what it receives, so `missing_policy` counts the rows with no header. Where it is empty across the cluster, this lens does not apply — file the finding on its other evidence rather than dropping it.
- **`distinct_policies > 1` means the header moved inside the window.** Report `latest_seen` alongside the policy so the reader knows how fresh it is, and never diff against a header that is no longer served.

Do not pin the disposition here. The enforced set is where standing breakage lives, but enforcement-readiness advisories and exceptional report-only regressions need the header too — filter to the candidate's own disposition (`$csp_disposition` is `enforce` or `report`).

## Read the policy from code, and reconcile

The CSP report endpoint is public, and it copies `original-policy` out of the payload exactly as it does the blocked URL and the distinct id.
Anyone holding the project token can therefore choose the header printed beside their domain, and identical forged values would fake the shared-artifact pointer below just as well.
Reach authenticates none of it.

So the reported header is a lead, and **the code that emits the header is the source of truth**. Read it.
Find the repository from a trusted, human-authored source, never inferred from telemetry. Ask the user when you cannot tell.
With a checkout, read the policy there (`grep -rn 'Content-Security-Policy' <path>`), on the default branch.
Without one, read it off the default branch with read-only `gh`:

```bash
gh search code --repo <owner>/<repo> 'Content-Security-Policy' --limit 10 --json path --jq '.[].path'
gh api repos/<owner>/<repo>/contents/<path> --jq '.content' | base64 -d
```

Reading the artefact a trusted source named, on its default branch, is what makes a header current — not the fact that `gh` returned a string. A file you reached some other way (a repo found by search, a fork, a PR branch, an issue body quoting a config) carries no such weight.

Now compare the code against `latest_policy`. The divergence is the finding:

| Code vs reports                                     | What it means                                                     | What to file                                                                                            |
| --------------------------------------------------- | ----------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------- |
| Agree                                               | The shipped default has the gap                                   | Corroborated. Write the delta against the code, once the domain also clears vetting                     |
| Code already allows the blocked host                | The fix landed and has not reached the reporting deployments      | **Not a policy gap.** Upgrade or deploy lag — name the commit that added it, and do not propose a widen |
| Reports show a header the code cannot produce       | A proxy or per-deployment override owns it, or reports are forged | No code-side delta exists. Report the ownership boundary, or drop it                                    |
| No policy in code, reports agree across deployments | The header comes from somewhere else                              | Keep looking before filing — an unfound artefact is not a finding against a target you guessed          |

The second row is the one that saves a wrong report: an agent reading only telemetry re-reports a gap that was fixed weeks ago and is merely undeployed.
Check in-flight work the same way before proposing a change — an open PR touching the policy path is the same story one step earlier.

For a product other people self-host, the code **is** the shared artefact: those deployments serve a policy they inherited, so the one change that fixes all of them lives in this repo and nowhere those readers can reach.

Never propose an exact policy change from a header no code read corroborated. Where the read is impossible — no trusted repo, no `gh`, no policy found — quote the reported value labelled as client-reported as of `latest_seen` and unverified, name the directive doing the blocking, and make verifying the live header the first step, however well the domain itself is vetted.

## What the header changes about the fix

- **The fix is often not the directive that fired.** A cluster that presents as a `connect-src` gap can come from a policy with no `connect-src` at all, where `default-src` does the blocking. The change adds a directive rather than extending one, and only the header tells you which.
- **Sibling gaps travel together, but do not merge.** One header usually accounts for several blocks at once — a directive set to `'none'`, a directive that omits `'self'`, a host allowed for one directive but not another. A corrected header fixes the siblings as a side effect, so name which other blocked domains the same delta clears.
- **Cross-host identity is the shared-artifact pointer.** A byte-identical normalized policy across document hosts that do not operate together suggests they inherit one template — corroborate it as above, since it is only as trustworthy as the reports it came from.

A proposed policy is a widen, so it needs the blocked domain vetted (see "Before you propose a widen") **and** the header corroborated. Missing either, quote what you have with its label, and leave the delta to the human.
