# Knowledge writer

An internal tool for now: it opens posthog.com docs pull requests for changes merged into PostHog repositories, and runs in one PostHog project per deployment.

- `KNOWLEDGE_WRITER_TEAM_ID`, `KNOWLEDGE_WRITER_USER_ID` and `KNOWLEDGE_WRITER_DOCS_REPOSITORY` configure the one writer. `writer_settings()` in `backend/settings.py` reads them, and nothing runs while any of them is unset. The merge check also reads `KNOWLEDGE_WRITER_DOCS_REPOSITORY` through `docs_source()`, with `KNOWLEDGE_WRITER_DOCS_SITEMAP_URL` and `KNOWLEDGE_WRITER_DOCS_URL_PREFIX` for the published pages.
- `KNOWLEDGE_WRITER_DOCS_PATHS` lists the folders of the docs repository a writer change may touch, comma-separated. Unset, publish uses the docs folder the merge check found by matching sitemap pages to files in the docs repository, and `contents/docs/` when it found none. Publish refuses a change to any other path, except a companion edit.
- Turning it into a customer feature means replacing `writer_settings()` with a team-scoped model and triggering from the GitHub App webhook, since a customer can't add a workflow and a secret to every repository.

## Not a security check

The knowledge writer is not a security check.
It assumes what it reads, merged pull requests and their discussion, has already been through a review that would have caught obvious problems.
So every source that arrives through GitHub is a merged pull request, never an open one.
The one open pull request a run builds on besides the writer's own is a maintainer's docs pull request from a branch of the docs repository (below), because its author can already push to the docs repository.
The one source that is never reviewed is docs feedback: text anyone can send from a docs page or through the MCP feedback tool.
A scout the writer owns reads that feedback and records findings that must match a schema. A finding starts a run only when the scout judged the page wrong and its quote of the page is on the page. Its text is marked untrusted, its run and pull requests are held to half of the caps, and its pull request is always a draft.
It still takes basic measures: a read-only docs token in the sandbox, a commit only the server makes, the path check below, and prompt markers around untrusted text.
It does not claim to detect or stop a bad actor, and it never runs or validates the code in a page it writes.
Whether a docs page is safe to build is the docs repository's call.

## Review before merge

A person reviews every writer pull request before it merges, and that review is the control the writer relies on.
Never auto-merge a writer pull request.
Each pull request asks the author of each source pull request to review it: they know the change best, and without the request nobody learns the pull request exists. A bot author gets no request.
A flagged pull request opens as a draft that lists what a reviewer should check first: grounding that did not run, added lines the server could not ground in the source change, edits to existing pages the merge check did not suggest, flagged nav or redirect edits, edits to rules files such as `AGENTS.md`, and a failed run of the docs repository's own format command.
A pull request still unapproved after 7 days with no new commit, and no writer run still writing onto it, closes and its branch is deleted, so unreviewed pull requests do not pile up in the docs repository.
Each closed pull request captures one `knowledge_writer outcome` event, since auto-merge needs a measured approve rate and time to approval.

Publish checks the `writer-change.json` the run uploads before it commits anything. It refuses what a reviewer cannot be relied on to catch or what would run when the site builds: paths outside the docs folders other than the companion files in `COMPANION_PATHS` and the existing `RULES_FILE_NAMES` files in the root or a folder above a changed page, non-text files, nav code that is not plain data, and redirects that leave the site or could take over a live page.
A nav or redirect edit it cannot tie to a page the change adds or removes is still plain data a reviewer can judge, so it opens a draft pull request that lists the edit instead of throwing the run away.
The sandbox cannot push, so the server commits exactly what it checked, on the docs integration's token, to a branch it creates from the base the run started on.
A run for a page that one open, unapproved writer pull request already changes starts from that pull request's head and joins it: the server fast-forwards its branch and adds the new source to its links, so related sources share one pull request instead of conflicting.
A run for a page that one maintainer's open pull request already changes starts from that pull request's head and opens on its branch, so the two do not conflict.
When that pull request closes, the writer's own is closed and its sources run again, because a squash merge leaves the stacked branch showing lines that already landed.
A joining run with anything to flag turns that pull request into a draft.
A run that joins or stacks takes only docs pages, the nav and redirects from that head and everything else from the default branch, because the head's rules and tool config may be unreviewed or out of date.
The checks are a second layer under the review, not a replacement for it.

## Rollout

Every gate below fails closed without an error, so a missing one looks like a quiet day of merges rather than a failure.
Check each one before reading silence as "no docs needed".
The two flags of the first two stages are the exception: a queued request waits while a flag is missing or cannot be read, so no queued request is lost to a failed read, and a merge check whose flag read fails records `admission_lookup_failed`.

Production needs, before any stage:

- The settings in the first bullet above, for the writer team.
- A GitHub integration on the writer team for each repository owner it touches: `PostHog`, to read merges, and the owner of `KNOWLEDGE_WRITER_DOCS_REPOSITORY`, to publish. [backend/README.md](backend/README.md) covers how one is picked.
- `GITHUB_APP_SLUG`, without which no open docs pull request counts as the writer's, so the open pull request cap stops working.
- `AI_GATEWAY_URL` and `AI_GATEWAY_API_KEY`, which the merge check's judge needs.
- The `knowledge_writer_merged_pull_requests` webhook consumer and the `knowledge-writer-merge-reconcile-schedule` Temporal schedule, which start the merge checks.

Stages, in order:

1. Shadow. Turn on [`knowledge-writer`](https://us.posthog.com/project/2/feature-flags/1036127), the kill switch, and keep [`knowledge-writer-agent-launch`](https://us.posthog.com/project/2/feature-flags/1036128) off. Every `master` merge gets a `knowledge_writer verdict` event, and intake returns `shadow` for each `needs_docs` one instead of starting a run. Before stage 2, check that verdicts arrive for each merge, that `reason: merge_check_failed` is rare, and that `needs_docs` verdicts name the right pages.
2. Launch. Turn on `knowledge-writer-agent-launch` and keep `knowledge-writer-open-prs` off. A `needs_docs` verdict starts a writer run whose finished draft is captured as a `knowledge_writer draft` event (outcome `logged`) with no pull request. No branch is created, and the event's `files` carry each changed file's patch. Read those drafts before stage 3.
3. Open pull requests. Create `knowledge-writer-open-prs-authors` before turning on `knowledge-writer-open-prs`, since a missing flag reads as unreadable and logs every draft with `author_flag_unreadable`. It is a person flag: add an author by adding their lowercased GitHub login to its `github_login` release condition. A finished run opens a draft pull request only for a listed author, and logs the draft with `author_not_opted_in` for everyone else. Widen that condition to grow the rollout. Pull requests open on `KNOWLEDGE_WRITER_DOCS_REPOSITORY`, held to `DAILY_RUN_CAP` and `OPEN_PULL_REQUEST_CAP` in `backend/logic/caps.py`. Check that finished runs upload a `writer-change.json` artifact and get a draft pull request, that no task carries a `knowledge_writer_pull_request_failure` state entry other than `author_not_opted_in` or `page_left_unchanged`, and which `WriterCapReached` alerts error tracking shows.

To back out, turn off `knowledge-writer-open-prs` to stop opening pull requests, or `knowledge-writer-agent-launch` to stop new runs, which still lets runs already going publish.
Turn off `knowledge-writer` to stop everything, publishing included.

## Docs feedback

A CDP webhook destination on `$scout_structured_output` for that scout sends `{"type": "docs_feedback_ready", "run_id": "{event.properties.run_id}"}` to `/webhooks/knowledge_writer/docs-reports`, signed with `DOCS_REPORT_WEBHOOK_SECRET`.
`python manage.py knowledge_writer_docs_feedback_scout` creates or updates the scout paused, with only `execute-sql` and the scout run tools, which needs the Signals flag `scouts-tool-access` on the team. Signals applies that tool list only while the flag is on, so pause the scout if the flag goes off. Enable the scout in Signals only after `knowledge-writer` and `knowledge-writer-docs-feedback` are on, and pause it there when either goes off, since the flags gate the intake, not the scout. The ping only wakes the writer: it reads the scout's latest record through the Signals facade, which accepts only records stamped by a real run. The team flag `knowledge-writer-docs-feedback` gates the intake.
A finding that passes its checks joins the docs queue like a merge, but a batch never mixes docs feedback with other sources, so a docs feedback run keeps its own caps, skips grounding and stays a draft.
A docs feedback run opens its draft under `knowledge-writer-open-prs` alone, since it has no source author to opt in. A run that finds the page right is captured with the outcome `left`.
