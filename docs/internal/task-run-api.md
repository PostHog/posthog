# Create tasks and start runs

`POST /api/projects/{team_id}/tasks/` creates a task without starting a run by default.
Set `start_run` to `true` to create the task and start its first background run in one request.
This mode uses the `tasks-mcp-agent-run-start` feature flag and the internal-project restriction.
A sandbox token can start a background agent run through `start_run` or the task `run` endpoint, within these rules:

- The token must be bound to a run of a task that the token's user created. Otherwise the response is `403` with code `no_actor`.
- A run that a sandbox started cannot start more runs, and neither can a resume of that run. A sandbox also cannot start a run of its own task. These cases return `403` with code `nested`.
- The new run can have open network access, write access to GitHub and every MCP connection of its creator. Its token holds the read-only scope preset. The starting run must have all of these. The response is `403` with code `restricted` when it has one of these limits:
  - Limited network access.
  - A read-only or scoped GitHub token, or a GitHub token that the caller supplied. A task or profile without write access to GitHub counts too.
  - A connector selection or an MCP agent identity. A run or profile that turns off some MCP tools counts too. So does a profile that turns off MCP Store servers or personal MCP servers.
  - A token that lacks a scope of that preset. A run on a person's own Claude or ChatGPT subscription holds no gateway scope, so it cannot start runs.
- The new run must use the same repositories, GitHub or GitLab connection and pull request authorship as the starting run. A connection added after the starting run began is refused. Its sandbox environment and custom image must be the starting run's or none. Otherwise the `run` endpoint returns `400` with code `invalid_input`. With `start_run`, the task is created without a run and the response carries the error in `run_error`.
- Every other gate runs as the token's user: the internal project, the `tasks-mcp-agent-run-start` feature flag, Desktop access, usage limits, and task visibility.
- One parent run can start up to 10 runs. A start that fails gives its slot back. Past the cap, the response is `429` with code `agent_run_fanout_cap`.
- Each user has hourly and daily limits on runs that sandboxes start. Past them, the response is `429` with code `agent_run_rate_limited`.
- The new run is always a background run. Its state records `agent_parent_task_id` and `agent_parent_run_id`, and callers cannot change or remove them.

Sandbox tokens still cannot start runs through warm creation, warm activation, warm resumes, cloud resumes, a `resume_from_run_id` on the `run` endpoint, custom image builder sessions, custom image builds, or the endpoints under `/tasks/{task_id}/runs/`.
A sandbox token cannot change a task's repositories or its GitHub or GitLab connection.
A sandbox token cannot create, change or delete sandbox environments.
A sandbox token cannot send commands to a run, get its connection token or relay its messages to Slack, unless the token was issued for that run.
The same applies to any change to a run that waits for its first message.
No sandbox token can send a command to a waiting run or get its connection token, including the token issued for that run.
A sandbox token cannot request an analysis of a run.
Requests through a PostHog connection keep the sandbox origin and the same run restrictions.
The origin marker does not grant sandbox access.
PostHog Desktop access, runtime access, and usage limits still apply.
PostHog Code's per-user gateway caps are disabled by default and apply only to configured users when enabled.
Repository-backed report discussions also require Desktop access.
PostHog Desktop makes at most one speculative warm request per composer draft, scoped to the account and project.
Selection changes before provisioning starts debounce into that request. Once provisioning starts, an incompatible selection change or abandoning the composer releases the unused run; the draft submits cold instead of warming again.
Submission takes ownership before navigation and only enables warm activation when it holds a matching lease. A late warm response is released, and releasing an unused run cannot cancel a run whose activation has already started.
When the warm response advertises `permission_mode_mutable`, permission-only changes retain the draft’s warm run. Submission targets that run by ID and the server must acknowledge the final mode before delivering the prompt; other selection changes still release the run. Older servers keep the strict matching behavior.
A successful submission gives the next draft a fresh warm-up budget. Remounting or retrying a failed submission does not.

The PostHog AI web composer starts warm-up when its input gets focus, including automatic focus when the composer opens, only when no repository is attached.
Warm-up requires AI data processing approval.
Warm-up waits for the saved task settings to load.
Attaching a repository releases an unused warm run and stops composer warm-up, including after typing.
An empty draft releases its unused warm run five seconds after the input loses focus.
After that release, focus alone does not start warm-up again in the same composer.
Typing still starts warm-up, and a successful submission lets focus start it again.

Opening Ask AI on a Self-driving inbox report warms a task sandbox for the discussion.

The response has status `201` and contains the task and its `latest_run`.
If task creation succeeds but run creation or dispatch fails, the response also contains `run_error`.
Keep the task ID and inspect its runs before you retry.
Do not repeat task creation to recover from a run failure.
If a database read fails after dispatch, the response still includes the created run.

The worker persists agent startup failures in `latest_run.state.startup_failure` from the failed readiness response for that run.
The object contains `provider`, `phase`, nullable `reason`, and `retryability` (`requires_action`, `transient`, or `unknown`).
Only validated provider reason codes can stop startup activity retries; log text is not used to classify them.
Failures that require action include the configuration problem and a recovery step in the run's error message.
`requires_action` means the current attempt needs a configuration or credential change before retrying, not that recovery is impossible.
Unknown failures keep the existing retry policy. Credit exhaustion is a separate gateway-token refusal: a new attempt rechecks credit availability after a top-up; topping up does not automatically resume a failed run.
Temporary Codex credential-service outages remain retryable. Missing or invalid subscription credentials preserve the provider's reconnect or token-relay instructions.
The worker records `agent_startup_attempt` immediately before a real launch and `agent_startup_success` after readiness succeeds.
Successful initialization clears the startup failure and clears the crash message while the run is non-terminal. A terminal run keeps its final error. A later failed attempt preserves the last completed startup as recovery evidence.
These startup state fields cannot be written, appended to, or removed through the run PATCH API, including by sandbox clients.
Recovery notifications bind the repository, provider, runtime, and startup time. Reusing an already healthy server preserves its original startup evidence.
Older agents may omit these fields; consumers must preserve the existing behavior when they are absent or invalid.

`branch` selects the base branch for the first run.
Optional run hints can be `null`.

User-created and PostHog AI tasks may target an unused warm run with `warm_run_id` when the warm response advertises `permission_mode_mutable`. All sandbox settings still need to match except permission mode.

The web composer also sends `warm_submission_id`, a UUID kept unchanged across request retries. If another submission already claimed the shared warm run, the new submission falls back to a cold task. Repeating the original submission cannot take that fallback after ambiguous delivery.
The server claims the run and requires an exact runtime acknowledgement of a changed mode before delivering the first prompt. Unsupported or unacknowledged mode changes release the warm run, remove its unused draft, and create a cold task; an ambiguous prompt delivery never falls back to another run.
Other origins do not advertise permission mutability. A failed `user_message` command returns an `id` that the caller can reuse as its JSON-RPC request ID when retrying. Confirmed nondelivery releases a direct message's activation claim; ambiguous delivery preserves it for that same-ID retry.

The PostHog AI task composer attempts one warm per draft after a 600 ms debounce. Permission changes keep a capable warm; other selection changes release it and submit cold. Emptying the draft for five seconds or completing a submission resets the budget. Resume warms retain strict permission-mode matching.

Pi runs reject ACP runtime, model, reasoning-effort, and permission-mode hints.
The combined request rejects `pending_user_artifact_ids` before it creates a task.
It also rejects inaccessible sandbox environments and custom images before task creation.
Custom images must be ready.
It also rejects signal-report tasks before creation so caller-selected origins cannot grant full MCP permissions.
Create these tasks without `start_run`, then start them through the report workflow.
To attach files, first create the task, then upload the files, then start its run.

`POST /api/projects/{team_id}/tasks/{task_id}/run/` starts a run for an existing task.
Its response includes `run_error` if workflow dispatch fails.
A resumed run keeps its previous base branch and agent source.
The server stores the base branch in `pr_base_branch`, including `null` for the repository default.
Resumes use only this protected value, not the editable run branch or `state.branch`.
Older runs without a stored base branch use the repository default.
Cloud resumes of agent-sourced runs require the agent-run feature flag and the internal-project restriction.
Warm resumes of agent-sourced runs return an empty response without creating a sandbox.
Agent-sourced runs do not reuse warm sandboxes.
A request may send the previous base branch or a branch that run worked on; any other branch is refused.
The bootstrap endpoint, `POST .../tasks/{task_id}/runs/`, does not accept the agent source.
Agent-sourced runs use the read-only MCP permission preset.
Run state updates cannot change or remove the run source or base branch.
The Slack actor fields `interaction_origin`, `slack_actor_user_id`, and `slack_actor_slack_user_id` are server-owned and cannot be changed, removed, or appended through run state updates.
The `state` field must be a JSON object.

Run responses omit internal cost accounting, including gateway request IDs.

GitHub credentials that require user action fail the run without retrying. Fresh runs and resumed sandboxes preserve the actionable error, and Temporal does not report these expected failures to error tracking.

Sandbox GitHub tokens are scoped to the repositories requested by the run.
A self-driving implementation run also gets the project's extra implementation repositories that share the selected repository's owner.
The server stores that list in `github_access_repositories` at creation and keeps it on resume.
Run state updates cannot change it, and the run does not clone those repositories.
When GitHub rejects a repository scope, the run refreshes installation access and resolves renamed repositories by their GitHub ID. Public repositories outside the installation can be cloned anonymously; private or missing repositories require the user to check repository access. Public-only access results are cached for five minutes before checking again. GitHub outages and connection failures remain retryable, including failures during token refresh.

Without an authenticated GitHub token, the agent can still read public repositories and repository files already in its workspace. It asks the user to connect GitHub when the work requires unavailable private repository or publishing access.

## Model selection

Task runs accept `gpt-6.1-sol` with the `codex` runtime adapter and `low`, `medium`, `high`, `xhigh`, or `max` reasoning effort.
The bundled Codex 0.165.0 runtime supports this model with ChatGPT subscription billing.
The task model catalog supplies the web and Desktop pickers with the model name, reasoning levels, and public price comparison.
The backend takes those facts, and the runtime adapter, from the AI gateway listing instead.
Each product names the model families it allows, such as `gpt-sol` or `claude-opus`, in `products/tasks/backend/logic/services/gateway_model_pin.py`.
A model the gateway lists in one of those families can run, and its gateway token can call it.
A model the gateway does not list cannot run on a product that names families.
Backend pickers offer the two newest versions of each family. Older versions leave those pickers, and a run's gateway token can still call them.
A new version does not change the default model or the capability slider.

## Event delivery

Cloud runs send live events through event ingest. Clients can replay only events mirrored into the backend stream.
Presence-gated runs do not mirror events while no reader is attached.
Reload the run's session logs to recover agent output.
Refetch the run for its current state because run-state and progress frames are not in those logs.
When available, sandbox provisioning records the installed agent package version in run state for terminal analytics events.
Failures before sandbox creation have no agent version.
When event ingest is enabled, the agent server does not also retain events for a disconnected SSE client.
An attached SSE client still receives live events.
Runs without event ingest buffer events until an SSE client attaches.
The Claude adapter forwards partial tool inputs without retaining each intermediate snapshot in session history.
Budget-steer notifications remain in the event stream.
The standalone agent-proxy asks the authenticated Django callback to queue each steer for analytics and retries a failed dispatch.
Direct Django ingest queues the same work without a callback, so analytics delivery does not delay later stream events.
A Celery task captures the event and retries upload failures up to five times with backoff.
Both paths preserve the event timestamp and derive the analytics event ID from the run and event sequence.
If an older payload has no timestamp, Django stores its first received time for retries and replays.
Successful captures are recorded for the event ingest token's lifetime so completed work is skipped on replay.

Interactive permission requests and questions can send a mobile push notification to the run's creator.
Event ingest, the agent-proxy callback and the sandbox relay share a notification gate keyed by run and permission request ID.
The gate retains each request for 24 hours after its push is successfully enqueued, so reconnecting does not repeat that notification.
This also applies when implementation or research work routes the push through report notifications.
Enqueue failures and transaction rollbacks leave only the short cooldown, allowing a later callback or relay replay to retry.
Requests share a 30-second per-run cooldown, applied before allocating a request deduplication key.
The push dispatcher also shares its per-run cooldown with turn-end awaiting-input notifications.
Permission request IDs must be non-empty and no longer than 200 characters.

## Run summaries

`PATCH /api/projects/{team_id}/tasks/{task_id}/runs/{run_id}/set_summary/` replaces the run's progress summary.
Send a JSON object with a `summary` string of 1 to 1,500 characters after trimming whitespace.
The endpoint requires permission to control the task. A task-bound sandbox token can update only its own task.
The update does not complete the run or change its structured `output`.
Cloud agent runs write the summary through the `task_summary_update` local tool; local Desktop sessions do not have the tool.
The tool belongs to the sandbox harness, so an agent calls it as `mcp__posthog-code-tools__task_summary_update`.
It is not in the PostHog MCP catalog, so tool discovery through the `mcp__posthog__exec` dispatcher never returns it.
Generic run-state updates cannot change the summary or its inherited value.

A resumed run uses its source run's summary until it saves a new summary.
Task details, paginated task lists, and task summaries include the effective `task_summary`.
Workflow summaries are visible only to the task owner or its authorized sandbox agent.
Shared workflow stream events always set `task_summary` to `null`.
Other task streams include the effective summary.

## Task status

Task details, paginated task lists, and task summaries include `status` and `status_reason`.
`status` is `queued`, `running`, `idle`, or `done`.
It is `null` on a task created before the field existed, until the status backfill reaches it.
`status_reason` says why an idle or done task stopped, for example `turn_closed`, `user_stopped`, or `unexpected_failure`.
Task details and task lists also include `status_detail`, the message from a failed run.
It is `null` for a caller who cannot read the latest run's analytics context.
`?task_status=` filters the task list on the task's own status.
`?status=` still filters on the status of the task's most recent run.

A done task refuses new runs, cloud resumes, and follow-up messages with `409`.
`POST /api/projects/{team_id}/tasks/{task_id}/close/` moves an idle task to done.
A task becomes done when every pull request it opened is merged or closed.
A task on one of these profiles also becomes done when a run completes: `review_hog`, `conversations.support_reply`, `signals.scout_suggestions`, `signals.scout`, `signals.scout_full_network`, `signals.first_report_scout` or `signals.first_report_scout_full_network`.
A task with no profile never becomes done.

A task with a cloud run in progress refuses another run or a cloud resume with `409`.
A run that is being canceled does not count.
A run that is waiting for its first message does not count until a message is on its way to it.
Neither does a run with no writes for 24 hours, which is marked failed when the next run starts.
A scheduled run that comes due while another run is in progress still starts.

## MCP tools

- `tasks-create` creates an idle task. It does not accept run-start inputs.
- `tasks-create-and-run` creates a task and starts its first run.
- `tasks-run-create` starts a run for an existing task.

The two run-start tools require the agent-run feature flag.
Sandbox tokens can use them only within the sandbox rules above.
These operations are not idempotent. If a response is lost, inspect the task and its runs before you retry.

## Mobile notifications and task pickup

Use `X-PostHog-Client-Platform: mobile` to identify mobile requests.
Tasks created on mobile can send task notifications.
A successful mobile run start, resume, user message, or permission response also enables notifications for that user.
Reads, presence updates, configuration changes, and failed actions do not enable notifications.
This choice persists when the user returns to the web app.

Continuing a task on mobile stops that user's automatic Slack mentions and proactive private-thread updates.
Shared replies and answers to direct Slack requests remain available.
This includes replies that restart a completed task.
Other participants keep their notifications.

Task notifications cover run results, input requests, replies, handoffs, and verified PR merges or closes.
Active task presence suppresses notifications on those devices.
The server prevents duplicate PR outcome notifications.

Report notifications cover new reports, work updates, and PR review or outcome updates, regardless of task origin.
Active presence in the report's implementation or research task suppresses its work-update notifications across that user's devices.
Report discussions use task notification preferences.
Reports with `output_destinations.inbox: false` do not send notifications.
Report notifications require `posthog-code-mobile-push`.
Ordinary task notifications do not require this flag.

`PATCH /api/users/@me/` sets notification preference booleans under `notification_settings`:

| Key                                  | Controls                     |
| ------------------------------------ | ---------------------------- |
| `mobile_push_enabled`                | All mobile notifications     |
| `mobile_push_tasks_enabled`          | Legacy Chat and Loops switch |
| `mobile_push_chat_enabled`           | Chat notifications           |
| `mobile_push_loops_enabled`          | Loop notifications           |
| `mobile_push_reports_enabled`        | New reports                  |
| `mobile_push_report_updates_enabled` | Report updates               |

New accounts default to `true`. Chat uses `mobile_push_chat_enabled` with `mobile_push_chat_attention_enabled`, `mobile_push_chat_mentions_enabled`, `mobile_push_chat_replies_enabled`, `mobile_push_chat_completions_enabled`, and `mobile_push_chat_pr_outcomes_enabled`. Reports use `mobile_push_report_updates_enabled` with `mobile_push_report_attention_enabled`, `mobile_push_report_completions_enabled`, `mobile_push_report_pr_ready_enabled`, and `mobile_push_report_pr_outcomes_enabled`. Both a feature's parent switch and its activity switch must allow delivery. New reports use `mobile_push_reports_enabled` separately. `thread_message` carries a recipient-specific `isMention` boolean.

Loops use `mobile_push_loops_enabled`, alongside each loop's delivery configuration. Existing `mobile_push_tasks_enabled` opt-outs initialize both Chat and Loops to off. A PATCH from an older client containing that legacy key still updates both feature switches, unless the request explicitly supplies an individual feature switch. Changing Chat notifications in the new app leaves loop alerts unchanged.

`mobile_push_snooze_enabled` controls local snooze reminders. The mobile app checks it alongside the master switch before scheduling and cancels pending reminders when it observes an opt-out. Other devices observe changes on their next foreground refresh.

Cancellation payloads identify the initiating user with `cancelledByUserId`; that user does not receive the cancellation alert. Completed non-interactive report work with an already attached, new PR awaiting review uses the PR-ready alert for eligible reviewers who allow it, sharing the normal PR deduplication key. Other recipients still receive the completion alert. Interactive runs keep completion alerts separate because PR artefacts identify the run, not the turn that produced them.
The delivery worker checks that the account is active, along with current preferences and access, before it sends a queued notification.
Task notifications require current viewer access to the task resource when queued and when delivered.
