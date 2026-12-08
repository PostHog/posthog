# Hogs MCP tools

[mcp/tools.yaml](mcp/tools.yaml) defines the Hogs tools on the PostHog MCP server.
Each tool calls an action of the topic API in [backend/presentation/views.py](backend/presentation/views.py), and Django checks the caller again on every call.
Hogs chat and board runs read the [working-with-hogs skill](skills/working-with-hogs/SKILL.md) as their instructions.

## Who can call the tools

A topic conversation run gets the `hogs:read`, `hogs_scout:read`, `hogs_scout:write` and `hogs_task:write` scopes.
A board task run gets the same scopes without `hogs_task:write`, so a task cannot start, wait for or answer other tasks.

When the caller is a task, `hogs-topic-list` and `hogs-topic-get` only see topics bound to that task: the topic whose conversation it is, or a topic with a board item that ran in it.
The Scout, routine, context, source and file write tools need a task credential, and a person signed in to the API cannot call them.
The Scout and routine tools also need access to the canonical project.
The task tools only work from the topic conversation's current run.

## Tools

| Tool                     | Scope              | What it does                                                                                                                                                                                                                                                                                                                                                                                  |
| ------------------------ | ------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `hogs-topic-list`        | `hogs:read`        | Lists the caller's active topics in the project, with ID, title, mission, conversation task ID and creation time.                                                                                                                                                                                                                                                                             |
| `hogs-topic-get`         | `hogs:read`        | Reads one topic with its `context`. See [Topic get](#topic-get).                                                                                                                                                                                                                                                                                                                              |
| `hogs-report-next-step`  | `hogs:read`        | Validates one proposed step while reviewing a report. Correct a refused step before retrying, then finish the report reply.                                                                                                                                                                                                                                                                   |
| `hogs-task-start`        | `hogs_task:write`  | Starts a child task with a title and a brief, and adds it to the topic board. It can name linked GitHub repositories to clone. Returns the board item, task and run IDs.                                                                                                                                                                                                                      |
| `hogs-task-wait`         | `hogs_task:write`  | Waits for up to 20 child tasks. When they finish, Hogs starts a new conversation turn with their results.                                                                                                                                                                                                                                                                                     |
| `hogs-need-respond`      | `hogs_task:write`  | Passes the person's first clear reply to the Hog's only open request. A task question receives the person's exact text.                                                                                                                                                                                                                                                                       |
| `hogs-proposal-respond`  | `hogs_task:write`  | Applies clear approval or decline on the first reply to the Hog's only open request, when that card is the named proposal.                                                                                                                                                                                                                                                                    |
| `hogs-stop-work`         | `hogs_task:write`  | Requests a stop for the Hog's current work or one task, from the person's current chat turn.                                                                                                                                                                                                                                                                                                  |
| `hogs-scout-create`      | `hogs_scout:write` | Creates a Signals Scout linked to the topic, with a name, instructions and an optional cron schedule. Pass `connector_server_ids` for the services it needs and can use for watches. Pass `insight_short_id` for a saved insight. A goal already checks its saved insight. The same definition returns the Scout that already exists.                                                         |
| `hogs-scout-set-enabled` | `hogs_scout:write` | Pauses or resumes a Scout linked to the topic.                                                                                                                                                                                                                                                                                                                                                |
| `hogs-routine-bind`      | `hogs_scout:write` | Shows an existing PostHog workflow under the topic's routines. It does not enable or run the workflow.                                                                                                                                                                                                                                                                                        |
| `hogs-topic-add-context` | `hogs_scout:write` | Saves a mission, goal or fact, or requests repository, connected service or PostHog access. Save a standing instruction as a fact when it has no matching permission. Use `origin: owner_said` for what the person just told you so Hogs links their message. Use `origin: data` with an evidence link or name for a fact you checked. Set `fact_only` when their message only shares a fact. |
| `hogs-topic-edit`        | `hogs_scout:write` | Changes a goal, renames the Hog, updates its portrait, unlinks a source, removes or restores a fact, lowers the budget, or makes a permission stricter from the active conversation.                                                                                                                                                                                                          |
| `hogs-topic-add-source`  | `hogs_scout:write` | Links a source, such as a dashboard, a channel or a page, to the topic by its connection, kind, ID and label. Linking it twice changes nothing.                                                                                                                                                                                                                                               |
| `hogs-topic-file-read`   | `hogs:read`        | Reads up to 16,000 characters of one text file in the topic, with its revision and the offset of the next part.                                                                                                                                                                                                                                                                               |
| `hogs-topic-file-write`  | `hogs_scout:write` | Saves a text file of up to 1,000,000 characters in the topic's files. A path that exists gets a new revision. A retry with the same request ID and path saves nothing new.                                                                                                                                                                                                                    |

The task tools, `hogs-topic-edit`, and `hogs-topic-file-write` take a request ID.
It can be any text up to 200 characters, such as a UUID or a short name.
Hogs turns a request ID that is not a UUID into a stable UUID for the topic.
A retry with the same request ID returns the first result and does not start a second task.
At most three child tasks run at once for each project member, across all of their topics.

The topic's **Start follow-up tasks** permission applies to `hogs-task-start`.
With an explicit **Ask**, the task waits in **Needs you** for the person's approval.
The result then has the status `needs_approval` and no task or run ID.
The task starts when the person approves it, and its result comes back in a later turn.
`hogs-task-wait` returns `needs_approval` for such tasks and registers no wait.
With **Deny**, the call fails and the Hog creates no task.
With **Allow** or the default chat behavior, the conversation can start the task directly. If a start fails, use the API's reason to explain what happened.
When the weekly budget is used, the tool returns `budget_used` with the reason "The weekly budget is used." The task stays in **Needs you** and has no task or run ID.

## Setup and goals

The first chat message can be the Hog's mission or a direct request. The Hog answers or acts even when no goal exists. When the person names something to improve or keep steady over time, the Hog searches saved insights with `insights-list` and verifies the events with `insight-get`. It links the matching insight when one exists and creates an insight only if none matches. The recap names the insight and measurement events. It asks at most one question if it cannot find or create a measure. Goal text contains no numbers and a goal needs no target. The Hog saves setup items directly, says what it saved, and can edit goals later with `hogs-topic-edit`.

Build proposals, task questions, and other requests appear in chat and in **Needs you**. The person can reply in chat or choose an option. On the first clear reply to the only open request, the Hog can use `hogs-need-respond`. The server forwards the person's exact words to a task question. Only the person can allow access, raise the budget or choose the model. Proposal approval also checks permissions, repository scope and budget. A finding without an idea is an informational chat message.

A task that needs an answer sets `needs_input` to true in its structured output. Use `question` for the one thing you need from the person, in one sentence. Use `details` for what you checked, if helpful. The request displays these separately.

Goal Scouts submit a qualitative explanation, what is unproven, and IDs from the frozen segment table. Hogs adds the actual measurements and decides how to proceed. An idea can ask the person a question, run a data check under an Allow permission and the Hog’s budget, or propose a change in a linked repository. A research question saves the person’s reply as a sourced fact. A product change requires repository access and approval. The displayed gap comes from the measurement and describes what was observed. Secondary effects are qualitative. Findings without a meaningful gap stay on the goal.

A Hog with goals has one primary goal. Other goals are secondary. Use `better_when` to say which direction is better and keep numbers out of goal text. Hogs compares each complete period with a frozen normal range. A goal can register that research is due.

A watch's instructions say what should trigger an alert or what each scheduled digest should cover. An alert stays quiet when its condition is not met. A digest requests a report on every run. The inbox can hold a quiet report under its actionability rules. A goal checks the saved measure on its own schedule. The Hog can offer a daily goal check in an ordinary reply when the person returns to the same measure.

## Topic get

`hogs-topic-get` returns the topic ID, title, mission, conversation task ID and creation time, and a `context` object with these keys:

- `goals`: each goal includes its insight, role, direction, rhythm, baseline and latest trend. A trend gives the state, the measured value, the complete calendar window and the check time. A goal with no check yet has a null trend. Funnel values are fractions.
- `facts` and `context_sources`: the Hog's saved facts and linked sources.
- `permissions`: the permission groups with each action's `key`, `label`, `value`, `default`, and any `detail` or `locked` flag. Use the row key with `SetPermission` to tighten a permission. The `rules` field remains for older clients.
- `goal_status`: each goal's recent checks, measured changes, proposals and questions.
- `open_proposals`: the open proposals shown in chat, with their IDs and proposed steps.
- `routines`: the linked routines, with ID, name, backend, external ID and trigger.
- `routine_results`: the paths of up to 64 routine result files, newest first.
- `files`: the paths of up to 200 other files in the topic, such as files the person attached, in path order. Read one with `hogs-topic-file-read`.
- `scouts`: the linked Scouts and up to 50 of their most recent reports. This list is empty when the caller cannot read Scouts and inbox reports.
- `github`: the GitHub repositories the person can link. Only the topic's own conversation gets this key.
- `mcp_servers`: the project’s MCP servers with `id`, `name`, `state`, `usable_by` and `href`. State is `not_enabled_in_project`, `not_connected`, `needs_reconnect` or `connected`. The use list can include `chat`, `tasks`, `watches` and `routines`. Use the server ID and purpose when requesting a connection with `hogs-topic-add-context`. The signed-in person confirms access.

If the owner has already shared the selected service with the relevant agent for watches or routines, the Hog uses that grant and skips the background access question.

The tool takes these optional parameters:

- `result_path` reads one file from `routine_results`. The response adds `context.routine_result` with up to 16,000 characters of text and a `next_offset`. Pass `offset` to read the next part.
- `workflow_server_id` adds the tools, input schemas and approval states of one selected connection usable by routines to `workflow_mcp.servers`. This requires workflow edit permission and the `project:read` and `hog_flow:read` scopes.

## Changing the tools

Edit `mcp/tools.yaml`, then run `hogli build:openapi` to regenerate the MCP tool definitions.
