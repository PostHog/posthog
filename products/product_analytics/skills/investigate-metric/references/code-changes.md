# Finding code and configuration changes

For any "why did X change?" question, not only scored anomalies.
A change to the product, or to how an event is captured, is a frequent cause of a metric movement.
Every change you find is a hypothesis. The playbook confirms or rejects it.

## Recent production changes

Call `posthog:change-feed-list` with `date_from` and `date_to` around the start of the anomaly.
Start the window a little before the first moved bucket. On a daily chart, start a day or two before it.
It returns feature flag and experiment edits, error tracking releases and annotations, newest first.

- Deploy annotations are often hidden from charts and from the annotations list in PostHog, so the user has probably not seen them. The change feed returns them.
- Deploys and releases can fill the page. When `has_more` is true, narrow the window, or set `kinds` to `["feature_flag", "experiment"]` for configuration edits only.
- When the tool does not exist, use the flag, experiment and annotation tools from step 2.3. `posthog:annotations-list` also returns hidden annotations, but it has no date filter.

## Code access

Check what code you can reach before you look for pull requests, and before you decide that there is no code context.
One cheap check is enough: `gh auth status`, a `GITHUB_TOKEN` in the environment, or a checkout of the repository (`git rev-parse --show-toplevel`).
A public repository can also be read without a credential, from its pages on GitHub, when you can fetch web pages.
Note what you found. It decides how you read a candidate change below.

## Merged pull requests

`posthog:pull-requests` exists only where a GitHub source is connected.
Where PostHog tools run through `exec`, run `info pull-requests` before you decide it is missing.
Start with a small page. The default page holds up to 1,000 rows, which is too large to read inline:

- `state: "merged"`, with `date_from` and `date_to` set to the same window as the change feed.
- `limit` of about 50.
- `repo` when the source syncs several repositories and you know which one ships the feature.

Widen only when nothing on the page fits. When `truncated` is true, narrow the window around the first moved bucket before you page with `offset`.
Look for titles that touch the event, the page or screen, the SDK, or the feature behind the metric.

The list gives each pull request's number, repository, title, author and times, with no description, file list or diff.
A title is a lead, not evidence.

A merge is not a deploy. When a deploy annotation or a release is in the window, use its time to place the change. Otherwise say that the deploy time is not known.

## Repository history

Use this when a repository is checked out, or when the check in **Code access** found a credential that can clone it.
Search for the metric, not only for the date window:

- Search the history for the event name and for the properties the insight filters on, such as `git log -S '<event_name>'`.
- Find the capture call site, then read the history of that file. The name can come from a constant or a helper, so follow it.
- Look for changes to how the event is captured: a rename, a moved or removed call, a new fire condition, a call behind a feature flag, an SDK upgrade, or a change to autocapture settings.

## Read a candidate before you name it

When a pull request or commit looks like the cause, read its description and its diff or file list before the answer names it.
Use the first way that works:

- With a credential: `gh pr view <number> --repo <owner>/<name>` for the description, and `gh pr diff <number> --repo <owner>/<name> --name-only` for the files, then the diff of the files that matter. For a commit, `git show --stat <sha>`.
- For a public repository without a credential: the pull request page `https://github.com/<owner>/<name>/pull/<number>`, and its diff at the same address with `.diff` appended.

Check that the diff touches what the metric depends on, such as the capture call, the page, or a property the insight filters on.
A change whose diff touches none of them is unlikely to be the cause, however well its title and timing fit.

When you cannot read a candidate, you can still name it as a lead.

## Confirm before you claim

Check that the movement starts when the change shipped. Zoom in at an hourly or minute interval around the deploy.
Then confirm in the playbook with a breakdown that separates the change, such as `app_version`, `$lib_version` or `$feature/<flag_key>`.

State the level of evidence for each change the answer names: read (description and diff), or matched by title and timing only.
Put it in `confidence_reason` in the chart explanation, or on the **Confidence** line of the written report.
A change matched by title and timing only does not count as a corroborating signal for confidence.

Link the pull request or commit as evidence. The chart explanation accepts a GitHub pull request or commit `url` in `evidence`. In the written report, add it under **Evidence**.

## No code context

This applies only after the check in **Code access** found no way to read the code.
When there is no repository, no pull request data, and no deploy annotation in the window, say so in the answer and add it under **Data gaps**.
Do not guess at what the code changed.
When the repository is private and no credential is available, ask the user to select the repository and run the investigation again.
