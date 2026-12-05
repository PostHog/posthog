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

| Tool                     | Scope              | What it does                                                                                                                                                                   |
| ------------------------ | ------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `hogs-topic-list`        | `hogs:read`        | Lists the caller's active topics in the project, with ID, title, mission, conversation task ID and creation time.                                                              |
| `hogs-topic-get`         | `hogs:read`        | Reads one topic with its `context`. See [Topic get](#topic-get).                                                                                                               |
| `hogs-task-start`        | `hogs_task:write`  | Starts a child task with a title and a brief, and adds it to the topic board. It can name linked GitHub repositories to clone. Returns the board item, task and run IDs.       |
| `hogs-task-wait`         | `hogs_task:write`  | Waits for up to 20 child tasks. When they finish, Hogs starts a new conversation turn with their results.                                                                      |
| `hogs-task-answer`       | `hogs_task:write`  | Sends the person's answer to a child task that asked a question, and resumes that task.                                                                                        |
| `hogs-scout-create`      | `hogs_scout:write` | Creates a Signals Scout linked to the topic, with a name, instructions and an optional cron schedule. The same definition returns the Scout that already exists.               |
| `hogs-scout-set-enabled` | `hogs_scout:write` | Pauses or resumes a Scout linked to the topic.                                                                                                                                 |
| `hogs-routine-bind`      | `hogs_scout:write` | Shows an existing PostHog workflow under the topic's routines. It does not enable or run the workflow.                                                                         |
| `hogs-topic-add-context` | `hogs_scout:write` | Saves a mission, goal, fact or rule on the topic. A new mission replaces the current one. A fact can carry a link to its evidence. Saving the same item twice changes nothing. |
| `hogs-topic-add-source`  | `hogs_scout:write` | Links a source, such as a dashboard, a channel or a page, to the topic by its connection, kind, ID and label. Linking it twice changes nothing.                                |
| `hogs-topic-file-read`   | `hogs:read`        | Reads up to 16,000 characters of one text file in the topic, with its revision and the offset of the next part.                                                                |
| `hogs-topic-file-write`  | `hogs_scout:write` | Saves a text file of up to 1,000,000 characters in the topic's files. A path that exists gets a new revision. A retry with the same request ID and path saves nothing new.     |

The task tools and `hogs-topic-file-write` take a request ID.
It can be any text up to 200 characters, such as a UUID or a short name.
Hogs turns a request ID that is not a UUID into a stable UUID for the topic.
A retry with the same request ID returns the first result and does not start a second task.
At most three child tasks run at once for each project member, across all of their topics.

The topic's **Start a follow-up task** rule applies to `hogs-task-start`.
With **Ask first**, the task waits in **Needs you** with the reason "A rule asks you to approve new tasks."
The result then has the status `needs_approval` and no task or run ID.
The task starts when the person approves it, and its result comes back in a later turn.
`hogs-task-wait` returns `needs_approval` for such tasks and registers no wait.
With **Block**, the call fails with a message that names the rule, and no task is created.
With no matching rule, the task starts at once.

## Topic get

`hogs-topic-get` returns the topic ID, title, mission, conversation task ID and creation time, and a `context` object with these keys:

- `goals`, `facts`, `rules` and `context_sources`: the topic's saved goals, facts, rules and linked sources.
- `routines`: the linked routines, with ID, name, backend, external ID and trigger.
- `routine_results`: the paths of up to 64 routine result files, newest first.
- `files`: the paths of up to 200 other files in the topic, such as files the person attached, in path order. Read one with `hogs-topic-file-read`.
- `scouts`: the linked Scouts and up to 50 of their most recent reports. This list is empty when the caller cannot read Scouts and inbox reports.
- `github`: the GitHub repositories the person can link. Only the topic's own conversation gets this key.
- `workflow_mcp`: the MCP store entries and the connections that workflows can use. The caller needs the `project:read` and `hog_flow:read` scopes and permission to edit workflows. A run limited to a list of MCP installations does not get this key, and neither does a call with `result_path`.

The tool takes these optional parameters:

- `result_path` reads one file from `routine_results`. The response adds `context.routine_result` with up to 16,000 characters of text and a `next_offset`. Pass `offset` to read the next part.
- `workflow_server_id` adds the tools, input schemas and approval states of that workflow connection to `workflow_mcp`.

## Changing the tools

Edit `mcp/tools.yaml`, then run `hogli build:openapi` to regenerate the MCP tool definitions.
