# Render API inventory

This inventory covers the workflow and maintenance tables in the [Render v1 API](https://api-docs.render.com/openapi/render-public-api-1.json).
All five endpoints use a Render API key as a Bearer token. The spec lists no separate scopes for these endpoints.
The key's user needs access to the workspace resources. When configured, the source sends `ownerId` on each request.

| Table               | GET path                                                                          | One row per                    | Primary key | Pagination           | Incremental candidate                        |
| ------------------- | --------------------------------------------------------------------------------- | ------------------------------ | ----------- | -------------------- | -------------------------------------------- |
| `workflows`         | [`/workflows`](https://api-docs.render.com/reference/listworkflows)               | Workflow service               | `id`        | Cursor               | `updatedAt`, no time filter                  |
| `workflow_versions` | [`/workflowversions`](https://api-docs.render.com/reference/listworkflowversions) | Workflow version               | `id`        | Cursor per workflow  | `createdAt`, no time filter                  |
| `tasks`             | [`/tasks`](https://api-docs.render.com/reference/listtasks)                       | Task definition                | `id`        | Cursor               | `createdAt`, no time filter                  |
| `task_runs`         | [`/task-runs`](https://api-docs.render.com/reference/listtaskruns)                | Task run, with nested attempts | `id`        | Cursor               | `startedAt` or `completedAt`, no time filter |
| `maintenance_runs`  | [`/maintenance`](https://api-docs.render.com/reference/list-maintenance)          | Maintenance run                | `id`        | None; unwrapped list | `scheduledAt`, no time filter                |

All five tables use full refresh. The source leaves `task_runs` off by default.
Paginated requests send `limit=100` and use the cursor from the last item for the next page.
The source lists workflows first, then sends `workflowID` for each workflow's versions. It caps each workflow at 500 pages.
