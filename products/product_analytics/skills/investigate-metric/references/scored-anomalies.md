# Reading scored anomalies

For a saved trends insight that anomaly scoring has scored, such as a series from the Anomalies tab or an anomaly alert.
The scores tell you which buckets to explain and how wide the cause is.
They do not tell you the cause. The rest of the investigation still does that.

## Check for the tool

`posthog:anomaly-insight-get` exists only where anomaly search is enabled.
Where PostHog tools run through `exec`, it is not in your own tool list: run `info anomaly-insight-get` before you decide it is missing.
Continue at step 2.2 as normal when:

- the tool does not exist,
- it returns a 404 (the insight is not scored, or anomaly search is not available for the project),
- it returns `scoring_enabled: false` and no buckets.

An investigation without scores is the same investigation, so do not report the missing scores as a gap.

## Read the scored history

The tool takes the numeric insight id. Get it from `posthog:insight-get` when you have only the short id.
Set `date_from` a few weeks before the flagged bucket, so the history around it is visible.
Pass `series_key` to narrow to one series only after you have looked at the scope (below).

- **Not scored is unknown, not zero.** A bucket with `scored: false` has null value, score and flag. Do not count it as a normal bucket or as a drop.
- **Values are from scoring time.** Late data can change a bucket after it was scored. Compare the flagged value with the live chart (`posthog:insight-query`) before you explain it.
- **Read the insight definition.** Smoothing, cumulative mode, formulas and math (unique users, sums, averages) change what a bucket value means.
- **Flagged buckets are the moments to explain.** When the user named no change, use them in place of [what-stands-out.md](./what-stands-out.md), strongest first.
- **For SQL, use `system.anomaly_scores`.** It has the same scored buckets, one row per insight, series and bucket, to join to other tables. Bound `bucket_start`, and count `flag` rather than comparing `score` across series. A bucket that was not scored has no row there.

## The AI judge is a hint

A flagged bucket can have a verdict from the AI judge in its detector `details`: a `kind` (spike, drop, flatline, trend break, level shift, pattern change) and a reason.
Use it to choose where to look first.
It is not a verdict on the cause and not evidence. Confirm or reject it with your own queries, and do not cite it as the reason for a finding.

## Scope

Look at every scored series of the insight on the flagged bucket:

- **Every series flags on the same bucket.** The cause is probably global: capture, a deploy, a data gap or a traffic change. Look at [code-changes.md](./code-changes.md) and at **Tracking regression** in [common-causes.md](./common-causes.md) early.
- **One series flags alone.** The cause is probably in that segment. Its breakdown value is your first filter.
- **Some series flag.** Find what the flagged series share, such as one platform or one region.

## Rule out scoring artifacts

Check these before you claim a real change:

- **A stored history of zeros.** A series that was zero or almost zero for most of its history flags on any small value. Say how many buckets were not zero.
- **Late or missing data.** The flagged value differs from the live chart now, or the buckets around it are not scored.
- **A drop to exactly zero.** This is almost always capture that stopped or data that has not arrived, not users who stopped. Check whether the event still arrives at all, at an hourly interval, and whether other events from the same source still arrive.
- **A ratio or average on a small count.** A percentage, an average or a formula can move a lot when the count behind it is small. Look at the numerator and the denominator.
- **The current partial bucket.** A bucket that has not ended reads low. Do not judge it against complete buckets.

## Always answer

Give the user an answer for every flagged bucket you looked at.
"This is an artifact, and here is why" is a valid result. In the chart explanation, it is a chapter whose `cause` names the artifact.
Then continue at step 2.2.
