# API

The HTTP surface — and, because of how PostHog's codegen works, considerably more than that.

These serializers are the source of truth for three downstream artifacts: the REST API itself, the generated frontend TypeScript types, and the 29 `autoresearch-*` MCP tools that the sandbox agent uses to drive its own training run.
A vague `help_text` here becomes a vague tool description that a model has to guess at. Treat serializer annotations as agent-facing documentation, because they are.

The `autoresearch-*` MCP tools that expose this API to the sandbox agent are declared in `../../mcp/tools.yaml`.

## What lives here

- `views/views.py`
  Five viewsets, registered in `../routes.py` under `project_autoresearch_*` basenames and nested pipeline-first.
  - `AutoresearchPipelineViewSet` — full CRUD plus the lifecycle actions: `train`, `score`, `validate_online`, `archive`, `pause`, `resume`, the pre-create helpers `templates`, `resolve-template`, `validate`, the read-only `online_performance`, which returns realized metrics per model per validated date from the validation runs, and `limits`, which returns the project's limits from `../limits.py` with its current usage.
    A `PATCH` on `limits` (the `update_limits` write action) sets or clears the project's own training spend cap, refuses a cap above the staff ceiling and any other limit with a 400, and refuses every sandbox request with a 403, the training agent included.
  - `AutoresearchTrainingRunViewSet` — read plus create, and **the agent's entire write surface**: `iterations`, `materialize-features`, `complete`, `artifacts`, `artifacts/upload`, `artifacts/get`, `artifacts/delete`, plus `history`.
    It also holds `stop`, which a person calls to end a live run through `../training/stop.py`. The training agent's sandbox gets a 403 from `stop`.
  - `AutoresearchModelViewSet`, `AutoresearchRunViewSet` — read-only.
  - `AutoresearchSuggestionViewSet` — human or agent hypotheses, plus `respond`.
- `views/serializers.py`
  Request and response shapes, plus `resolve_target()`, which turns a pipeline's `target_event` or `target_definition` (an action reference) into the resolved target the rest of the product uses.
  It refuses the product's own `autoresearch_prediction` event, and an action with a step that can match it, because the labeler and online validation exclude that event from every scan.

## Access control

Every viewset sets `scope_object = "autoresearch"` and splits `scope_object_read_actions` / `scope_object_write_actions`, so custom actions are classified explicitly rather than inheriting a default.
`AutoresearchAccessPermission` gates on the `autoresearch` feature flag via `../access.py`.
`train` also calls `training_refusal()` from `../access.py`, the gate the sweep's kickoff uses. It refuses a deactivated organization with a 403 whose `code` is `organization_deactivated`, because session auth passes `ActiveOrganizationPermission`, and an organization that has not approved AI data processing with a 403 whose `code` is `ai_data_processing_not_approved`.

**A new `@action` must be added to one of those two lists.** Omitting it is not a compile error and not a test failure — it is a permissions bug.

## The agent is a client here

This is the part that makes this package unusual. During a training run the sandbox agent is an authenticated API client, and `AutoresearchTrainingRunViewSet` is how it records everything it does:

```text
agent                                    server
  │  POST training_runs/<id>/iterations   →  validated, stored as AutoresearchIteration
  │  POST .../materialize-features        →  features + labels parquet into its sandbox
  │  POST .../artifacts/upload            →  bundle files into object storage
  │  POST .../complete                    →  server-side champion selection
```

Consequences worth internalizing:

- **Everything the agent sends is untrusted.** SQL it submits gets executed; paths it supplies become storage keys. `iterations` runs it through `../training/recipe_validation.py` and `artifacts/upload` through `normalize_artifact_path()` / `MAX_ARTIFACT_BYTES` in `../training/artifacts.py`. A bundle holds at most `MAX_BUNDLE_FILES` (facade) files, and `model.pkl` is reserved for the framework's fit.
- **The write surface closes when the run does.** `iterations`, `materialize-features`, `complete`, `artifacts/upload`, and `artifacts/delete` all require the run to be RUNNING (or PENDING for `complete`), so a finished run's artifact bundle is frozen — scoring reads it, nothing rewrites it. Artifact reads stay open. Recording, uploading and deleting take the run row lock that completion takes, so the status check and the write see one state: an iteration cannot land on a completed run, and a bundle file cannot change after completion validated the bundle. Recording also refuses a new `iteration_number` once the run's `iteration_budget` is used.
- **Nested writes are bound to the pipeline in the URL.** A run id under another pipeline's route is a 404, the same as the nested reads.
- **A baseline names only the current champion.** `iterations` accepts `baseline_of_model` only when it is the pipeline's current champion, and on one iteration per run, because promotion compares every other iteration with the baseline's score.
- **`complete` does not accept a champion.** It triggers `complete_training_run()` in `../training/promotion.py`, which picks the champion server-side from the recorded iterations. The agent cannot promote itself.
- **A suggestion only moves forward.** `respond` refuses a status below the current one (queued, picked up, then acted on or dismissed), refuses `acted_on` until an iteration is linked, and requires a reason to dismiss; recording an iteration with `parent_suggestion` is what advances a suggestion to `acted_on`. The same status again only updates the note.
- **`materialize-features` is sandbox-scoped.** It verifies the sandbox belongs to this training run before writing anything into it, resolves the sandbox provider from the persisted sandbox id, and writes each request's parquet into its own directory so overlapping requests cannot read each other's files. It runs caller-authored HogQL, so it needs `query:read` on a scoped token and takes the ClickHouse throttles, like the pipeline viewset's query-backed actions.
- If the agent cannot reach these tools, a run burns its full budget doing nothing and fails with `"Agent recorded no iterations before the run ended."` That symptom is almost always MCP connectivity, not the model.

## Where the rest of the system meets this package

- **Routing** — `../routes.py` (`register_routes`), nested pipeline → models / runs / training_runs / suggestions.
- **Frontend types** — generated into `../../frontend/generated/` via drf-spectacular + Orval. Never hand-edit those; change the serializer and regenerate with `hogli build:openapi`.
- **Calls into** — `../training/` (train, complete), `../inference/` (score), `../evaluation/` (validate_online), `../dataset/` (validate, templates, `resolve_target`).

## Declare the response when it differs from the request

`create` validates with `AutoresearchPipelineCreateSerializer` but responds with `AutoresearchPipelineSerializer`. drf-spectacular infers responses from `get_serializer_class()`, so without an explicit `responses=` it documents the _write_ shape as the response.

That broke the MCP build: `autoresearch-create` sets `enrich_url: '{id}'`, the generated handler read `result.id`, and the declared type had no `id`. Now pinned with `@extend_schema(responses={201: AutoresearchPipelineSerializer})`.

Any action whose response shape differs from its request needs the same treatment — the mismatch is invisible in Python and only shows up as a TypeScript error two codegen steps downstream.

## When editing this flow

- **Annotate everything.** `help_text` on fields, `@extend_schema` on custom actions. These flow straight into MCP tool schemas and generated types; an unannotated action produces an empty schema an agent cannot use.
- **Classify every new `@action`** into `scope_object_read_actions` or `scope_object_write_actions`.
- **Validate everything the agent can write**, in the viewset, before it reaches storage or the query engine.
- Regenerate after serializer changes (`hogli build:openapi`) and commit the generated files — CI checks for drift.
- Keep champion selection out of this layer. Endpoints record and trigger; `../training/promotion.py` decides.
- **If you add an endpoint or change the agent's write surface, update this file to match.**
