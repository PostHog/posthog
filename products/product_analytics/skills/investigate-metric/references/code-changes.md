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

## Merged pull requests

`posthog:pull-requests` exists only where a GitHub source is connected.
Where PostHog tools run through `exec`, run `info pull-requests` before you decide it is missing.
Call it with `state: "merged"` and the same window.
Look for titles that touch the event, the page or screen, the SDK, or the feature behind the metric.

A merge is not a deploy. When a deploy annotation or a release is in the window, use its time to place the change. Otherwise say that the deploy time is not known.

## Repository history

Use this when a repository is checked out, or when you can clone it with the credentials you have.
Search for the metric, not only for the date window:

- Search the history for the event name and for the properties the insight filters on, such as `git log -S '<event_name>'`.
- Find the capture call site, then read the history of that file. The name can come from a constant or a helper, so follow it.
- Look for changes to how the event is captured: a rename, a moved or removed call, a new fire condition, a call behind a feature flag, an SDK upgrade, or a change to autocapture settings.

## Confirm before you claim

Check that the movement starts when the change shipped. Zoom in at an hourly or minute interval around the deploy.
Then confirm in the playbook with a breakdown that separates the change, such as `app_version`, `$lib_version` or `$feature/<flag_key>`.

Link the pull request or commit as evidence. The chart explanation accepts a GitHub pull request or commit `url` in `evidence`. In the written report, add it under **Evidence**.

## No code context

When there is no repository, no pull request data, and no deploy annotation in the window, say so in the answer and add it under **Data gaps**.
Do not guess at what the code changed.
When you cannot clone the repository because no credential is available, ask the user to select the repository and run the investigation again.
