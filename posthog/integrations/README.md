# Integrations SDK

The integrations SDK is the only way to read and write `Integration` rows (`posthog/models/integration/model.py`).
The rows move to a separate credentials service soon.
The SDK is a small, closed set of operations, so only its transport changes after the move.
No operation returns a queryset, and no operation runs caller code inside the transaction of the backend.

```python
from posthog.integrations import IntegrationManager, IntegrationNotFound, IntegrationRecord
from posthog.integrations.fields import IntegrationReferenceField
```

The rules for callers are in `AGENTS.md`.

| Module               | Holds                                                                      |
| -------------------- | -------------------------------------------------------------------------- |
| `__init__.py`        | The public names                                                           |
| `accessors.py`       | The operations and their scope rules                                       |
| `backend/`           | The storage backends: `StorageBackend`, `DjangoBackend`, `FakeBackend`     |
| `testing.py`         | `fake_integrations_backend` for tests                                      |
| `catalogue.py`       | The kinds and their auth types (hand-written)                              |
| `kinds_generated.py` | One accessor class per kind, generated from the catalogue                  |
| `contracts.py`       | `IntegrationRecord`, `IntegrationPatch`, `IntegrationUsage` and the errors |
| `source_kinds.py`    | The registry of warehouse source kinds                                     |
| `usages.py`          | The registry of usage providers                                            |
| `lifecycle.py`       | The registry of the delete and saved hooks                                 |
| `fields.py`          | `IntegrationReferenceField` for DRF serializers                            |
| `references.py`      | `IntegrationReference`, the stored string form of a row reference          |

The model module imports `catalogue.py`, `contracts.py` and `enums.py`. These modules must not import the model.
`__init__.py` loads `IntegrationManager` on first use for the same reason.

## Read rows

An accessor fixes the kind, the auth type, or both. Each operation takes `team_id` first and returns rows in the scope of the accessor only.

| Accessor                                 | Rows                                                   | Operations       |
| ---------------------------------------- | ------------------------------------------------------ | ---------------- |
| `IntegrationManager.github.oauth`        | One kind with one auth type                            | Reads and writes |
| `IntegrationManager.stripe.any`          | One kind with every auth type                          | Reads and delete |
| `IntegrationManager.kinds("slack", ...)` | Several kinds, with the default auth type of each kind | Reads and delete |
| `IntegrationManager.any`                 | Every kind with every auth type                        | Reads and delete |
| `IntegrationManager.source(kind).token`  | Warehouse source rows of one kind with one auth type   | Reads and writes |
| `IntegrationManager.source(kind).any`    | Warehouse source rows of one kind with every auth type | Reads and delete |

Only `IntegrationManager.source(kind)` reads warehouse source rows (rows with `config["warehouse_source_type"]`).
The other accessors skip them, because their config has the shape of the warehouse source, not of the kind.
Code that handles every row the same way, such as the integrations list and delete API, adds them with `with_source_rows()`:

```python
IntegrationManager.any.with_source_rows().delete(team_id, integration_id)
IntegrationManager.slack.any.with_source_rows().list(team_id)
IntegrationManager.kinds("github", "stripe", auth_types="any").with_source_rows().get_many(team_id, ids)
```

Reads:

- `get(team_id, id)` returns the row, or raises `IntegrationNotFound` when the row is not in the scope.
- `get_many(team_id, ids)` returns `{id: row}` for the ids in the scope.
- `find(team_id, external_id=..., where={...})` returns the oldest matching row or `None`.
- `list(team_id, external_id=..., where={...}, newest_first=False)` and `exists(...)`.
- `find` and `exists` also take `team_ids=[...]` instead of `team_id`, for example the teams of an organization. Pass exactly one of the two. An empty `team_ids` matches no row.
- `usages(team_id, id)` returns the PostHog objects that use the row.

These reads go across teams, for example to the teams that share one GitHub installation:

- `list_by_external_id(external_id, team_ids=None)` returns the rows with this external id.
- `get_by_external_id(external_id, id)` returns the row with this id and this external id, or raises `IntegrationNotFound`.
- `count_by_external_id(external_id)` and `exists_by_external_id(external_id)`.
- `count_by_external_ids(external_ids)` returns `{external_id: count}` in one read, for a list page.

They need an accessor with a kind: on `IntegrationManager.any` they raise `ValueError`, because external ids are unique only per provider.
Do not take the first row of `list_by_external_id` without `team_ids`: the rule `github-installation-first-team` flags it for GitHub.

### List rows across teams

`list_across_teams(CrossTeamFilter(...))` is the one cross-team list operation.
Use it only for sweeps, admin and management commands, and reads for an organization (pass the team ids of the organization).
Request code that reads one team uses `list`.
In the credentials service, only the web, Celery and Temporal deployments can call it, and the service audits each row that it returns.
Like the other cross-team reads, it needs an accessor with a kind, and it keeps the scope of the accessor (kinds, auth types, warehouse source rows).

```python
from posthog.integrations import CrossTeamFilter, IntegrationManager

rows = IntegrationManager.email.any.list_across_teams(
    CrossTeamFilter(where={"verified": True}, where_in={"domain": ("example.com",)}, exclude_team_ids=(team_id,))
)
```

Every field of `CrossTeamFilter` is optional. The fields that are set combine with AND:

| Field                           | Selects the rows                                                                                            |
| ------------------------------- | ----------------------------------------------------------------------------------------------------------- |
| `team_ids`, `exclude_team_ids`  | Of these teams, or not of these teams. An empty `team_ids` selects no row.                                  |
| `created_by_ids`                | That these users created. An empty tuple selects no row.                                                    |
| `external_id`                   | With this external id.                                                                                      |
| `where={key: value}`            | Whose config key equals the value. The same rules as `find(where=...)`.                                     |
| `where_in={key: (values, ...)}` | Whose config key equals one of the values. It does not take `None`.                                         |
| `where_iexact={key: text}`      | Whose config key holds this string, ignoring case. A key can name one nested key, such as `"account.name"`. |
| `has_config_key=key`            | That have this config key, with any value.                                                                  |

Rows come back ordered by id, oldest first, or newest first with `newest_first=True`.
To read in pages, pass `limit`, and pass the last id of a page as `after_id` for the next page.
For a sweep over many rows, read in pages, so that one call does not load every row of a kind.
The operation has no count and no list of team ids: take them from the rows.

`IntegrationManager.kinds(...)` takes `auth_types`: `"default"` (the default auth type of each kind), `"any"` for every auth type, or a list of auth types.

Reads do not load the GitHub repository cache (`repository_cache`, `repository_cache_updated_at`), because the list can be large.
Read it with `get_repository_cache(team_id, id)`, which returns a `RepositoryCache`.
Store a fetch with `set_repository_cache(team_id, id, repositories=..., updated_at=...)`. Pass `repositories=None` when the list did not change, so the list is not written again.
`expire_repository_cache_by_external_id(external_id)` marks the list of every team's row with this external id as stale.

`where` compares named config keys for equality, for example `where={"region": "eu"}`.
Equality also compares the JSON type, so `where={"installation_id": "123"}` misses a row that stores the number `123`.
For a GitHub installation, use the external id, which always holds the installation id as a string: `IntegrationManager.github.oauth.find(team_id, external_id=str(installation_id))`.
It does not accept lookups (`a__b`), nested values or the keys that the SDK writes (`auth_type`, `warehouse_source_type`), and raises `UnsupportedIntegrationFilter`.
When you need more, add a named method to the SDK.

Each operation has an async form with an `a` prefix: `aget`, `alist`, `aupdate`, and so on.

## Write rows

Only an accessor with one auth type can write, because a new row has exactly one auth type.

- `create(team_id, external_id=..., config=..., sensitive_config=..., created_by_id=...)`. It raises `IntegrationConflict` when the team already has a row of the kind with this external id, of any auth type.
- `upsert(team_id, external_id, config=..., ...)` returns `(row, created)`. It replaces the config of an existing row and clears its `errors`, because a new config is a reconnect. `created_by_id=None` keeps the creator of an existing row. It raises `IntegrationConflict` when the existing row is not in the scope, for example a row with another auth type.
- `update(team_id, id, config_patch=..., config_remove=..., sensitive_config_patch=..., errors=...)` merges a patch. `errors=None` keeps the errors.
- `update_where(team_id, where={...}, patch=...)` patches every row of the team whose config matches `where`, under row locks, all or none. It returns `UpdatedRows`: the matched rows after the write, and the ids of the rows that changed.
- `update_by_external_id(external_id, patch)` patches the rows of every team that are in the scope. It writes only the rows that the patch changes, in one `bulk_update`, and returns their count. A `bulk_update` sends no `post_save` signal.
- `change_external_id(team_id, id, external_id)` gives the row another external id. It raises `IntegrationConflict` when the team already has a row of the kind with that id.

Delete rows with `delete(team_id, id)`. It raises `IntegrationInUse` with the usages when other objects use the row. Pass `ignore_usages=True` to delete it anyway.
`delete_by_external_id(external_id)` deletes the rows of every team in one transaction. Like `list_by_external_id`, it needs an accessor with a kind.
Both deletes run the delete hooks first. `create`, `upsert` and `update` run the saved hooks after the write. See "Run work on delete and write".

An OAuth accessor (`IntegrationManager.<kind>.oauth`) also refreshes access tokens:

- `refresh_access_token(team_id, id, stale_access_token=None)` locks the row, refreshes the token when it expires soon, saves the new tokens and returns the row.
  Pass the token that the provider refused as `stale_access_token`, to refresh also when it is still the stored token. An empty string matches a row without an access token.
  When another worker already stored a newer token, the row comes back without a refresh.
  The lock stops two workers from spending the same refresh token, which matters for providers that rotate refresh tokens (Resend, Jira).
  A refresh that fails does not raise: the row comes back with `errors` set.
  It raises `ValueError` for a kind that `OauthIntegration` cannot refresh.

## Rows are read-only

The SDK returns rows typed as `IntegrationRecord`, a read-only `Protocol`:
`id`, `reference`, `team_id`, `kind`, `integration_id`, `config`, `sensitive_config`, `errors`, `created_at`, `created_by_id`, `auth_type`, `display_name`, `access_token`, `refresh_token` and `can_be_managed_by_creator(user_id)`.
`config` and `sensitive_config` are `Mapping`s, so mypy rejects `row.config["x"] = 1`.
Mypy also rejects `.save()`, `.delete()`, `.refresh_from_db()`, managers and related rows such as `row.team`.
Use `row.team_id` and `row.created_by_id`, and load the team or the user from their own models.
Write with `update` or `upsert`. Read the row again with `get` after a change.
To set a foreign key to a row, set the id column: `task.github_integration_id = row.id`.

`reference` is the string form of the row reference (see "Store a reference outside a serializer"). Store it instead of `id`.

With `DjangoBackend` the rows are still model instances at runtime. `FakeBackend` returns `FrozenIntegrationRecord`s with the same reads.
A later change returns frozen records from every backend. It must first move the callers that need a model instance (for example the callers that read `row.team`) onto SDK operations.

The per-kind adapters next to the model (`SlackIntegration`, `GitHubIntegration`, `OauthIntegration`, ...) take an `IntegrationRecord`.
They write their row through the SDK with the helpers in `posthog/models/integration/row_writes.py`: `update` for a patch, and `refresh_access_token` for OAuth tokens.
After a write, an adapter holds the row that the SDK returned. Read the tokens from that row (`adapter.integration`, or the return value of `refresh_access_token()`), not from the row that you gave to the adapter.
While the rows are model instances, `keep_caller_row_current` also copies the stored values into the row that you gave to the adapter, so old callers keep working.
Some adapters still narrow the row to the model with `integration_model`, because callers outside the package read model-only attributes from `adapter.integration`.

## Storage backends

The accessors hold the scope rules: the kinds, the auth types, the warehouse source rows and the reserved config keys.
They send the storage work to one `StorageBackend` (`backend/protocol.py`), which `current_backend()` returns.
The primitives take and return plain data (`RowScope`, `RowFilter`, `CrossTeamFilter`, `NewIntegration`, `IntegrationPatch`, records), so a backend can send them over HTTP.

| Backend                       | Rows                                                                    |
| ----------------------------- | ----------------------------------------------------------------------- |
| `DjangoBackend` (the default) | The `Integration` model. The only SDK code that queries it.             |
| `ServiceBackend`              | The credentials service, over HTTP. Returns `FrozenIntegrationRecord`s. |
| `FakeBackend` (tests)         | A dict in memory. Returns `FrozenIntegrationRecord`s.                   |
| `ShadowReadBackend`           | No rows of its own. See "Shadow reads" below.                           |

The connector gateway service has no database.
For each call it installs a `SnapshotBackend` (`products/warehouse_sources/backend/connector_gateway/snapshot_backend.py`) that holds the rows Django resolved for the call.
It is read-only: a token refresh raises `TokenRefreshRequired`, and Django refreshes the token.

`INTEGRATIONS_STORAGE_BACKEND` (`django` or `service`) chooses the backend of a deployment. No deployment uses `service` yet.
With `django`, a deployment that sets both `CREDENTIALS_SERVICE_URL` and `CREDENTIALS_SERVICE_INTEGRATIONS_SIGNING_KEY_PATH` gets `ShadowReadBackend(DjangoBackend(), ...)`.
Without them it gets `DjangoBackend` and one info log line.

`ServiceBackend` notes:

- It signs a token for each request (`_ops_for` names the operations), with EdDSA (Ed25519). The private key comes from the file at `CREDENTIALS_SERVICE_INTEGRATIONS_SIGNING_KEY_PATH`, read once per process. `CREDENTIALS_SERVICE_URL` is the service address. A single-ref call names exactly that ref, and each token has one owner. A cross-team token has none.
- A plain read of the service returns no secrets. A team read gets the secrets of its rows from `POST /resolve`, and keeps them in memory for at most 60 seconds, never past the expiry of the access token. A write in the same process clears the entry. A write in another process can stay hidden for up to 60 seconds.
- `list_across_teams` returns rows without secrets. A read of their secrets raises `IntegrationServiceError`. Read the row with `get`.
- `without_secrets()` returns a backend on the same transport whose `find`, `list` and `get_by_external_id` return rows without secrets and never call `POST /resolve`. With `max_rows`, a read that lists rows raises `ServiceRowLimitExceeded` at the first row past the limit. The shadow reads across teams use it.
- `change_external_id` and `refresh_access_token` raise `NotImplementedError` until the service has routes for them.
- It maps each service error code to an SDK exception. A code with no SDK exception raises `IntegrationServiceError`. A transport failure or a key service failure raises `IntegrationServiceUnavailable`.

To use the fake in a test:

```python
from posthog.integrations.testing import fake_integrations_backend

with fake_integrations_backend() as backend:
    row = backend.seed(team_id=team.id, kind="slack", external_id="T1")
    assert IntegrationManager.slack.oauth.get(team.id, row.id) == row
```

`FakeBackend` calls no provider. Pass `token_refresher` to return the patch that a token refresh stores.

To add an operation:

- When existing primitives can do it, add only the accessor method in `accessors.py`.
- When it needs a new storage step, also add the primitive to `StorageBackend` in `backend/protocol.py`, implement it in `backend/django_backend.py` and `backend/fake_backend.py`, and add a case to `test/test_backends.py`, which runs against every backend. When the service has a route for the step, add it to `backend/service_backend.py` and to the stub in `test/credentials_service_stub.py`. Otherwise skip the case for the service backend.

## Pick an auth type

Each kind supports some of three auth types, and has one default:

| Auth type     | Use it for                                                                                      |
| ------------- | ----------------------------------------------------------------------------------------------- |
| `oauth`       | A connection that the provider manages: an OAuth grant or an app installation                   |
| `token`       | One static secret: an API key, a personal access token, a bot token or a webhook secret         |
| `credentials` | Several typed-in fields: host, user and password, an access key and a secret, a service account |

Use the auth type of the rows that your code can handle.
A kind class has an attribute only for the auth types that the kind supports, so mypy rejects `IntegrationManager.github.credentials`.
Use `.any` only when your code handles every auth type of the kind the same way, for example a picker or a delete.

A row stores its auth type in `config["auth_type"]` only when it is not the default of its kind. The SDK writes that key. Do not write it yourself.

## Add a kind

1. Add the kind to `Integration.IntegrationKind` in `posthog/models/integration/model.py`.
2. Add the kind to `KINDS` in `catalogue.py`, with its default auth type and its other auth types.
3. Run `hogli build:projections --only integration-kinds` and commit `kinds_generated.py`.

Use `IntegrationKind` from `posthog.integrations` for kind values in code, not `Integration.IntegrationKind`.

The default of a kind is stored data. Do not change the default of a kind that has rows.

Warehouse source kinds are not in the catalogue. The warehouse product registers them at startup with `register_source_kinds`, and callers reach their rows through `IntegrationManager.source(kind)`.
A warehouse source row has `config["warehouse_source_type"]`. Every other accessor skips these rows unless you call `with_source_rows()`, and `IntegrationManager.source(kind)` reads only these rows.

## Mirror to the credentials service

`mirror/` copies `posthog_integration` rows to the credentials service (`PUT /v1/integrations/mirror`) while Django stays the source of truth.

- `mirror/snapshot.py` reads the row from the primary database by its id. A row that is gone gives a delete. The delete keeps no tombstone when the team is gone. The snapshot checks the team in the database, because a task argument is not proof. A row is refused when it belongs to another team, or when its id was never given out, because a tombstone for a future id would refuse the real row later. A `sensitive_config` key with ciphertext under it goes to `legacy_unreadable_keys`, not to the service. A `sensitive_config` that is not a JSON object sends `{}` and `["__all__"]`. A row with an integer that a JSON number cannot carry exactly (above 2^53) is refused, because the service would round it.
  So a kind must store a large external id in `config` or `sensitive_config` as a string, not as a number. An id is an identifier, not a quantity, and every reader that parses JSON numbers as doubles (the service, the frontend) rounds a large one. `tiktok-ads` stores its advertiser ids as strings for this reason (`posthog/models/integration/tiktok_ads.py`).
- `mirror/client.py` sends rows of one team, at most 100 rows and about 512 KB in one request. A row larger than the 1 MiB service body limit is not sent and gets the outcome `oversized`. The worker deployment signs the token, and the token owner is the team.
- `mirror/tasks.py` holds `mirror_integration_row` on the `integrations` Celery queue. The broker carries ids only. It retries an unavailable service, a failed primary database connection and a lost race (`conflict` with code `concurrent_write`), up to 8 times. On a key conflict with another mirrored row, it mirrors that row first and then tries once more. A key conflict that is still there retries the task later, because the task of the other row may not have run yet. A refused or oversized row does not retry, because a retry sends the same row. It does nothing when `CREDENTIALS_SERVICE_URL` is empty.
- `mirror/signal_handlers.py` holds the `post_save` and `post_delete` receivers on `Integration`. They are the one exception to the rule against model signal receivers, because the mirror must see every write, also a team delete and the writers that do not use the SDK. `DjangoBackend.update_by_external_id` writes with a `bulk_update`, which sends no signal, so it schedules each changed row itself.
- `mirror/schedule.py` enqueues the task with ids only, after the transaction commits. A rollback enqueues nothing. It skips a save that writes only the GitHub repository cache columns. Before it enqueues an upsert, it checks the rollout flag for the team and kind. `update_by_external_id` checks the flag one time for all of its teams. The task checks the flag again for the current kind of the row before it sends, and counts an upsert with the flag off as `dual_write_off`. A delete skips the flag, so a removed credential does not stay in the service. A failure to enqueue is counted and logged, and never reaches the writer.
- Some writes send no signal, so the hooks do not see them: a queryset `update()` outside the SDK, and the `SET_NULL` of `created_by_id` when a user is deleted. The reconcile repairs these rows.
- `mirror/backfill.py` and the command `backfill_integrations_to_service --kind <kind>` copy the existing rows of the teams enrolled for the kind. The command runs without a signing key, so it only pages the ids in id order, keeps the enrolled teams, and enqueues `mirror_integration_rows_batch` tasks of at most 100 ids of one team, at `--rows-per-second` (default 50, a finite number), saving up at most one second of quota while it scans. It enqueues the ids of each page before it reads the next and prints the last id of each page; `--after-id <id>` resumes after it. When the flag evaluation fails for a team, the command does not enqueue its rows, reports them as not checked, and exits with an error, so a rerun picks them up. The task evaluates the rollout flag again with `fresh_dual_write_enabled`, past the 60-second cache. The SDK can still use flag definitions up to its poll interval old. When the flag is off, the task counts the rows as `dual_write_off` and sends nothing. When the evaluation fails, it counts them as `flag_unavailable` and retries. Otherwise it sends the rows in one request with origin `backfill`. When the service refuses the request as invalid, it sends each row alone and drops only the invalid rows, counted as `failed`. It retries only the rows that are still pending, and counts each give-up by its reason with `operation="backfill"`. A second run gets `unchanged`. `--dry-run` only counts. `--unreadable-csv <path>` writes the team id, the legacy id, the kind and the names (never the values) of the unreadable `sensitive_config` keys of the enrolled rows.

| Metric                                                             | Answers                                                                                                     |
| ------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------- |
| `integrations_mirror_rows_total{kind, outcome}`                    | What the service did with each mirrored row                                                                 |
| `integrations_mirror_task_retries_total{reason}`                   | How often the task retries (`unavailable`, `database`, `concurrent_write`, `key_conflict`)                  |
| `integrations_mirror_task_give_ups_total{reason, kind, operation}` | How many rows the task stopped retrying. An `operation="delete"` give-up is not sent again by a later write |
| `integrations_mirror_lag_seconds`                                  | Time from the Django commit to the mirror answer                                                            |
| `integrations_mirror_enqueue_failures_total{kind}`                 | How many committed writes did not get a mirror task                                                         |

`outcome` is a service outcome, `oversized`, `dual_write_off`, a refusal (`team_mismatch`, `lossy_number`, `unallocated_id`), `unavailable`, `database`, or `failed` (the task or the service failed in another way).

### Reconcile

`mirror/reconcile.py` compares the Django rows of one kind with the copies in the service.
It pages `POST /v1/integrations/mirror/digests` with a new random 32-byte salt for each request, and computes the same salted digest of each Django row.
No config, secret or digest leaves either store, and the logs carry ids and categories only.
A mismatch counts only when a second read, `--settle-seconds` later (default 90), still shows it.
The second read runs in its own Celery task with a countdown, so no worker waits out the delay.
A run confirms at most 10,000 mismatches.
It counts the rest under their first category, unconfirmed.
Use the backfill for a kind with more missing rows.

| Category             | Meaning                                                                         | Repair                                 |
| -------------------- | ------------------------------------------------------------------------------- | -------------------------------------- |
| `match`              | Same version and content, or deleted in both stores                             |                                        |
| `missing_in_service` | The Django row has no copy                                                      | Mirror the row                         |
| `service_behind`     | The copy has an older version                                                   | Mirror the row                         |
| `orphan_in_service`  | The copy is live, and the Django row is gone                                    | Mirror the delete                      |
| `content`            | Same version, different digest                                                  | Mirror with `force`, only on `--force` |
| `metadata`           | The team or the deleted flag differ, or the creator differs at the same version | None                                   |
| `service_ahead`      | The copy has a newer version than Django                                        | None. Alert, never repair              |
| `digest_error`       | The service cannot read the secret, or Django cannot digest it                  | None                                   |
| `not_enrolled`       | The team does not dual write the kind                                           | Ignored                                |

A repair enqueues `mirror_integration_row` with origin `repair`.
A retried repair keeps origin `repair`; only a write becomes `retry`.
An hourly Celery beat task (`reconcile_enrolled_integration_kinds`) runs a count-only reconcile of each kind that a payload of the rollout flag names, one kind after the other, in one task.
A payload with every kind (`*`) adds only the kinds that have Django rows.
Without loaded flag definitions, it takes the kinds that at least one team with a Django row of that kind dual writes.
To repair, run `python manage.py reconcile_integrations_with_service --kind <kind> --repair [--force]`.
The command only enqueues the Celery task, because toolbox pods cannot sign service requests.
The hourly run makes one push to the one Pushgateway group `integrations_mirror_reconcile`, with:

- `integrations_mirror_reconcile_category_rows{category}`: the rows of the run by category, summed over its kinds.
- `integrations_mirror_reconcile_rows{kind, category}`: confirmed mismatches by kind, only the non-zero counts.
- `integrations_mirror_reconcile_kinds{outcome}`: the kinds that the run `reconciled`, and the kinds that `failed` and so have no counts.

The push replaces the counts of the previous run, so a mismatch that is gone loses its series.
All kinds of a run share one budget of candidates for the confirm pass.
The command does not push: its counts are in the `integrations_reconcile_finished` log line.
Keep the pushed series bounded. Do not push a group or a series per kind: the gateway does work for every series it holds on each push, and too many slowed every client of the gateway.
Repairs count in `integrations_mirror_reconcile_repairs_total{kind, category}`.

## Roll out and roll back the mirror

Roll out one kind at a time, in each region (US and EU).
The `integrations-service-dual-write` flag selects the teams, and its payload selects the kinds (see `rollout.py`).

1. Add the kind to the flag payload for one test team.
   From then on, each committed write of that team copies the row to the service.
2. Copy the existing rows of the team with `backfill_integrations_to_service`.
3. Compare the two stores with `reconcile_integrations_with_service`.
   The hourly reconcile does the same comparison for every team in the rollout.
4. Watch the mirror metrics:
   - `integrations_mirror_rows_total{kind, outcome}`: `conflict`, `owner_mismatch`, `rejected`, `oversized`, `failed` and the refusals must stay near 0.
   - `integrations_mirror_task_give_ups_total{reason, kind, operation}`: must stay at 0. A lost delete (`operation="delete"`) does not come back with a later write.
   - `integrations_mirror_task_retries_total{reason}`: a sustained rise means that the service or the database fails.
   - `integrations_mirror_lag_seconds`: the time from the Django commit to the mirror answer.
5. Widen the flag to more teams, then to all teams. Do steps 2 to 4 again after each step.

The kind is done when the reconcile finds 0 confirmed mismatches over 24 hours, in each region.

To roll back a kind:

1. Remove the kind from the flag payload. Wait at least 60 seconds, so that each process reads the new flag value.
2. Run `python manage.py purge_integration_mirror --kind <kind> --dry-run`.
   It shows the Django rows of the kind by team, and the teams for which the flag still enables the kind. It enqueues nothing.
3. Run `python manage.py purge_integration_mirror --kind <kind>`.
   The command enqueues the `purge_integration_mirror` task on the `integrations` Celery queue, because only the worker deployment can sign a purge.
   The task deletes the copies page by page through `POST /v1/integrations/mirror/purge`.
4. Watch `integrations_mirror_purge_runs_total{kind, result}` and `integrations_mirror_purge_rows_total{kind}`.
5. Wait 30 minutes after step 1, then run step 3 again.
   A mirror task that was queued or waiting for a retry before step 1 can still send a row, and the service then stores a new copy or tombstone.
   The retries of one mirror task end within about 21 minutes (8 retries, at most 10 minutes apart).
   The second run must purge 0 copies: `integrations_mirror_purge_rows_total{kind}` must not rise, and the task log `integration_mirror_purge_finished` must show `purged=0`.
   If it purged copies, wait 30 minutes and run it again.

The selected teams:

- Without `--team`, the task purges the copies of the kind in every team, delete tombstones included.
  The flag check covers every team that has a Django row of the kind.
- With `--team <id>` (repeat it for more teams), the task purges the copies of those teams only, and the flag check covers those teams only.

The command and the task refuse to purge when the flag still enables the kind for a selected team.
They also refuse when the flag cannot be evaluated for a selected team, for example during a flags outage or when the PostHog SDK is disabled in that process.
This check reads the flag without the 60-second cache.
`--force` skips that check. Use it only when you know that the flag value is wrong.
A team with only tombstones in the service is not in the flag check without `--team`.

| `result`       | Meaning                                                                                                                  |
| -------------- | ------------------------------------------------------------------------------------------------------------------------ |
| `complete`     | The service answered its last page                                                                                       |
| `page_limit`   | The task stopped after 2000 pages (1M copies). Run the command again to continue                                         |
| `refused`      | The flag enabled the kind again before the task ran, or could not be evaluated. Fix the flag, then run the command again |
| `retry`        | The service or the database was unavailable. The task starts again from the first page later                             |
| `gave_up`      | The service or the database stayed unavailable after 3 retries. Run the command again later                              |
| `failed`       | The service refused the request, or answered a page that the task does not understand                                    |
| `unconfigured` | `CREDENTIALS_SERVICE_URL` is empty on the worker, so the task did nothing                                                |

A purge is idempotent, so you can run it again at any time.

### Flag targeting

`rollout.py` evaluates each flag for a team with the team's organization and project groups.
It also sends a `region` person property from `CLOUD_DEPLOYMENT` (for example `US` or `EU`).
Without `CLOUD_DEPLOYMENT`, it sends no `region`.
Every region evaluates the flags against one PostHog project, and team ids are not unique across regions.
So in production, target organization UUIDs, and add a `region` condition when a release must stay in one region.
Never target team ids.

### Shadow reads

The `integrations-service-shadow-read` flag selects the teams and kinds whose reads also go to the service for a comparison.
The caller always gets the Django result.
The payload is `{"kinds": ["slack"], "sample_percent": 100}`:

- `kinds` is a list of kinds. `"*"` means every kind.
- `sample_percent` is an integer from 1 to 100. It is 100 when the payload has no `sample_percent`.
- Any other `sample_percent` (0, 101, a string, a float, `null`) makes the payload malformed. A malformed payload gives no kinds and one warning log line.

A team shadow reads a kind only when the dual-write flag also holds the kind for the team.
`shadow_read_enabled(team_id, kind)` checks both flags.
`shadow_read_settings(team_id)` returns the kinds and the sample percent of the shadow-read flag only.
`shadow_read_settings_for_teams(team_ids)` does the same for many teams, with one `Team` query for the teams that are not cached.
`cached_shadow_read_settings(team_id)` reads only the 60-second cache, and returns None on a miss. It makes no SDK call and no query.
`shadow_read_off_everywhere()` reads only the loaded local flag definitions.
A failed evaluation is not cached, as for the dual-write flag.

To roll back shadow reads for a kind, remove the kind from the shadow-read flag payload.
`INTEGRATIONS_STORAGE_BACKEND` stays `django`.

`ShadowReadBackend` (`backend/shadow_backend.py`) wraps `DjangoBackend` and does the shadow reads.
It shadows `get`, `get_many`, and `find`, `list`, `exists` and `count` with a `team_id`.
It also shadows the reads across teams. See "Reads across teams" below.
Every other operation goes to Django only: the writes, `find` without a `team_id`, `count_by_external_ids`, the token refresh and the repository cache.
The caller gets the Django result, or the Django error.
`IntegrationNotFound` from Django is a result too, and the caller still gets the error.

On the caller thread, the wrapper does in-memory work only, in this order. A step that fails stops the shadow read. No error reaches the caller.

1. Stop when the loaded flag definitions show the shadow-read flag as off. The wrapper reads them at most every 10 seconds.
2. Stop when the cached flag value of the team lacks the kind. A cache miss continues.
3. Stop when the row limiter refuses the read.
4. Stop when the token bucket of the process is empty.
5. Copy the Django result into plain data. The copy leaves out `refresh_token`, and the `client_secret` of an OAuth row, because `resolve` never returns them. A result of more than 50 rows is not copied. The worker gets a job that only runs the flag gate and the sample, then counts `skipped_large`.
6. Give the job to the shadow worker of the process. A full queue counts `dropped_queue_full`.

The job runs on the worker thread:

1. Evaluate both flags for the team (60-second cache). When the shadow-read flag lacks the kind, stop and count nothing. When the dual-write flag lacks it, count `dual_write_off`.
2. Apply `sample_percent`. A skipped sample counts nothing.
3. When a Django row holds a number that JSON cannot carry exactly, count `excluded_lossy_number` and do not call the service.
4. Do the same read on a `ServiceBackend` with the caller `integrations-shadow`, a 2-second timeout, one attempt and no cache of secrets.
   The scope of the read holds only the enrolled kinds, and each resolve token names them, so the service decrypts no row of another kind.
   `get_many` reads only the enrolled rows that Django returned. A `list` that matches more than 50 service rows counts `skipped_large` and resolves nothing.
5. Compare with `shadow/compare.py`, count the outcome with the kind of the row, and log one warning for an outcome other than `match`. The log holds ids, the kind, the operation, the outcome, the reason and field names, never a value or a digest.

Kinds:

- A read that names its kinds uses those kinds. A read of every kind uses the kinds of its Django rows. A read of every kind with no Django row is not shadowed.
- `find`, `list`, `exists` and `count` that include source rows (`with_source_rows()`) are not shadowed. The service lists source rows mixed with other rows only for a token that names no kind, and every shadow token names the enrolled kinds.
- A refused kind (`forbidden_kind`) counts as `forbidden`, also when Django found no row, because a row of another kind and a missing policy entry give the same answer.
- `get_many` and `list` compare each enrolled kind on its own and remove the rows of other kinds on both sides.
- `exists`, `count` and a not-found answer cannot be split by kind. They are shadowed only when the read names its kinds and every one of them is enrolled. The outcome counts once for each kind.
- A warehouse source row counts with its real kind.

Limits, per process:

| Limit                             | Value                                                 |
| --------------------------------- | ----------------------------------------------------- |
| `get`, `get_many`                 | Once per 10 minutes (±20%) per operation, team and id |
| `find`, `list`, `exists`, `count` | Once per 30 minutes per operation, team and filter    |
| Row limiter size                  | 10,000 keys, the oldest out first                     |
| Token bucket                      | 6 reads a minute, burst 3                             |
| Worker queue                      | 100 jobs, one service request at a time               |
| Result size                       | 50 rows                                               |

#### Reads across teams

The wrapper also shadows these reads:

- `list`, `exists` and `count` without a `team_id`: with `team_ids`, or for every team.
- `get_by_external_id`.
- `list_across_teams`. A paged read (`after_id` or `limit` set) is not shadowed and counts nothing.

These reads differ from the team reads:

- The flags gate (team, kind) pairs. A list read covers each named kind for each team of its Django rows and each team that the read names. So a row of a named kind that only the service holds still counts.
- Step 2 on the caller thread stops only when the cached flag values of every pair lack the kind. The caller thread reads at most 201 rows of the result.
- The job evaluates both flags for the teams of the pairs, with one `Team` query for each flag on a cold cache (60-second cache). It counts `dual_write_off` once for each kind that the shadow-read flag holds for a team and the dual-write flag does not.
- The job removes the rows of a pair that is not enrolled on both flags from both sides before the compare. When no pair is left, the job counts nothing.
- A row only in the service, of a team that is not in the pairs, leaves the compare.
- The job replays the read with its scope narrowed to the enrolled kinds. It sends one request for each group of kinds that share the same enrolled teams.
- `list_across_teams`, and `list`, `exists` and `count` with `team_ids`, name only the enrolled teams of the group in the replay. The service route stays the same.
- A read by external id (`get_by_external_id`, and a `list` of every team by external id) sends the enrolled teams as `team_id`. A `list` of every team with a config filter sends them as `team_ids` of `list_across_teams`.
- A service row of a pair that the replay did not ask for counts `mismatch` for each enrolled kind, and the job compares nothing. The log names no id of that row.
- One sample decision covers the whole read. It uses the lowest `sample_percent` of the enrolled teams.
- `exists` and `count` are shadowed only when the read names its kinds and its teams (`team_ids`), and every (team, kind) pair is enrolled. A read of every team or of every kind is not shadowed.
- `get_by_external_id` is shadowed only when Django finds the row. A Django not-found names no team, so no flag can gate it.
- A read that does not name its kinds is not shadowed, because the service reads across teams only for named kinds.
- A read that includes source rows (`with_source_rows()`) is not shadowed, as for the team reads: the service refuses it for a token that names kinds.
- The compare uses the metadata, the config, `errors` and the external id. It never reads or compares a secret: the wrapper does not read `sensitive_config` of the Django rows, and the shadow backend does not call `POST /resolve`.
- A deployment without a policy entry for the service op of the read gets 403 and counts `forbidden`. The `integrations_shadow_read_failed` log line names the operation, the service op (`read_by_external_id`, `list_across_teams` or `read`) and the kinds.

Limits of the reads across teams, per process:

| Limit         | Value                                                                                                       |
| ------------- | ----------------------------------------------------------------------------------------------------------- |
| Row limiter   | Once per 60 minutes per operation, scope and filter, in a limiter of its own. Team lists count in any order |
| Token bucket  | The same bucket as the team reads                                                                           |
| Result size   | 200 rows, 200 (team, kind) pairs, and a `count` of 200                                                      |
| Service rows  | 200 rows for the whole job, shared by its groups. The shadow stops reading pages at the next row            |
| Teams         | 20 teams per read. The job evaluates the flags of at most 20 teams                                          |
| HTTP attempts | 20 per replay, shared by all groups and pages. Empty responses also use an attempt                          |
| Replay time   | 2 seconds to send requests and accept responses, shared by all groups and pages                             |

A larger read counts `skipped_large` after both flag gates on the worker, and makes no service request.
When the service returns more than 200 rows for a read, the job counts `skipped_large` and compares nothing. The limit counts every row that the service sends, also rows that the auth type filter of the client drops.
The attempt limit allows one request per team for a single kind. The time limit gives the replay the time of one shadow request on the shared worker.
The worker checks the remaining time before each attempt and uses it to cap the connect and read timeouts. An in-flight request can run past the replay deadline because these timeouts apply to individual network operations.
When an attempt would exceed the budget or a response arrives after the deadline, the job counts `skipped_budget` and skips the comparison.
A read that the token bucket refuses keeps no limiter interval, so the next read of the same filter can try again.

Outcomes of `integrations_shadow_read_total`:

- `match`, `mismatch`: the rows are the same, or they differ.
- `missing_in_service`, `extra_in_service`: a row is only in Django, or only in the service.
- `service_behind`, `service_ahead`: the `source_version` of the service row is below, or above, the Django `row_version`.
- `unreadable`: neither side can decrypt the secrets. When only one side can, the outcome is `mismatch`.
- `excluded_lossy_number`, `dual_write_off`, `skipped_large`, `skipped_budget`, `dropped_queue_full`: the read was not compared.
- `forbidden`: the service refused the token of this deployment (403). The service needs a policy entry.
- `unavailable`: a timeout, a connection error, a 5xx or a 429.
- `error`: any other failure.

`dropped_queue_full` counts before the flag evaluation, so its `kind` can be a kind outside the payload. Every other outcome counts only after the flag gate.

Security: a sampled read uses the real `POST /resolve` route.
So the decrypted secrets of a sampled row travel from the service to a Django process that already holds the same secrets.
`resolve` never returns `refresh_token`, or the `client_secret` of an OAuth row.

## Metrics

`observability.py` records Prometheus metrics for every operation.
The `instrumented` decorator on each accessor method does this, so a new operation needs only the decorator.
An async form counts as the operation it calls.
No label holds a team id, an integration id, an external id or a config value.
A failure in the metric code is logged and never reaches the caller.

| Metric                                                                             | Answers                                                                 |
| ---------------------------------------------------------------------------------- | ----------------------------------------------------------------------- |
| `integrations_sdk_operations_total{operation, accessor, kind, auth_type, outcome}` | Which operations, accessors, kinds and auth types callers use           |
| `integrations_sdk_operation_duration_seconds{operation, accessor, outcome}`        | How long each operation takes                                           |
| `integrations_sdk_rows_returned{operation, accessor}`                              | How many rows `list`, `get_many` and `list_by_external_id` return       |
| `integrations_sdk_rows_written_total{operation, kind}`                             | How many rows `update_by_external_id` and `delete_by_external_id` touch |
| `integrations_sdk_token_refresh_total{kind, result}`                               | How often a refresh is needed, and how often it fails                   |
| `integrations_shadow_read_total{kind, outcome}`                                    | How each shadow read ended (see "Shadow reads")                         |
| `integrations_shadow_read_duration_seconds`                                        | How long the service read of a shadow read takes                        |

- `accessor` is `named` (one kind), `any` (`IntegrationManager.any`), `kinds` (`IntegrationManager.kinds(...)`) or `source` (`IntegrationManager.source(kind)`).
- `kind` is `multi` for `any` and `kinds`.
- `auth_type` is `oauth`, `token`, `credentials` or `any`.
- `outcome` is `ok`, `not_found`, `conflict`, `in_use`, `unsupported_filter`, `unsupported_auth_type` or `error`. `error` is any other exception, which the SDK raises again unchanged.
- `result` is `fresh` (no refresh needed), `refreshed` (the token expires soon), `stale_token` (refreshed only because the caller passed the stored token) or `error` (the refresh failed).

## Report usages

A product that uses integration rows reports them from `products/<product>/backend/integration_usages.py`:

```python
def integration_usages(team_id: int, integration_id: int) -> list[IntegrationUsage]: ...
```

The SDK finds the module on the first call to `usages` or `delete`. Code outside a product calls `register_usage_provider` instead.
The product sets `IntegrationUsage.type` (for example `warehouse_source`, `workflow`, `hog_function`, `batch_export`). The integrations API names these types in its error when a delete finds usages.

## Run work on delete and write

Do not add a foreign key to `Integration` or a model signal receiver on it. They stop working when the rows leave the Django database.
The mirror receivers in `mirror/signal_handlers.py` are the only exception, and they go away with the Django rows.
Put the work in a hook. A product defines its hooks in `products/<product>/backend/integration_hooks.py`:

```python
def before_integration_delete(row: IntegrationRecord) -> None: ...
def after_integration_saved(row: IntegrationRecord, *, created: bool, config_changed: bool) -> None: ...
```

The SDK finds the module on the first delete or write. Code outside a product calls `register_delete_hook` or `register_saved_hook` from `lifecycle.py` when its module loads.

- `delete` and `delete_by_external_id` run the delete hooks before the backend deletes the rows, in one transaction of the Django database. A hook that raises rolls back the delete and the work of the other hooks.
- A delete hook does the work of a foreign key: a CASCADE deletes the rows that point at the row, and a SET_NULL clears the column. The foreign keys still exist and do the same work after the hooks, so a delete hook must be idempotent.
- Put work outside the database, such as a Celery task or an API call, in `transaction.on_commit`.
- `create`, `upsert` and `update` run the saved hooks after the write. `config_changed` is True when the write can change the config. An `update` runs the hooks also when the patch changes nothing. A saved hook that raises is logged, and the write stays.
- `update_by_external_id`, `change_external_id` and `refresh_access_token` do not run the saved hooks.
- The model signal receivers on `Integration` stay for the writers and deletes that do not use the SDK, such as a team delete. A receiver with a hook returns early when `sdk_runs_hooks()` is True, so its work happens once.

## Reference a row from a serializer

Use `IntegrationReferenceField` from `posthog.integrations.fields` instead of a `PrimaryKeyRelatedField` on `Integration`.
It reads the team from the serializer context, so a row of another team does not exist for the field.
Pass `kinds=[...]` to accept only rows of these kinds.
With `kinds`, the field accepts only the default auth type of each kind, because code that reads a kind expects its usual config shape.
Pass `auth_types=[AuthType.TOKEN]` to accept other auth types, or `auth_types="any"` to accept every auth type.
The field never accepts a warehouse source row.

## Store a reference outside a serializer

A model that points at a row without a foreign key stores the reference as a string, for example `ExternalDataSource.credentials_integration_id`.
Rows in the credentials service get a UUID id, and keep the int id of a row made before as `legacy_id`.
So the string is a decimal legacy id (`"123"`) or a lowercase hyphenated UUID.
Write it with `str(IntegrationReference.from_legacy_id(row.id))`, and read it with `IntegrationReference.parse(value)`, which raises `ValueError` for any other form.
The accessors take int ids, so pass `reference.legacy_id`. A UUID reference cannot resolve yet: treat it as "not found".

## Why direct model use fails CI

The semgrep rule `.semgrep/rules/devex/integration-model-through-sdk.yaml` finds uses of the model outside the SDK: imports of `Integration`, its managers (`objects`, `_default_manager`, `_base_manager`, also through `IntegrationRecord`), `apps.get_model` lookups of it, relation fields to it, `select_related` and `prefetch_related` on an integration relation, `integration__` lookups (as keyword arguments or as strings), `integration_set`, and `.save()` on a row.
The "Integration model ratchet" step in `.github/workflows/ci-security.yaml` compares the findings per file with `model_access_baseline.txt`.
It fails when a file has more findings than its baseline count, and also when it has fewer.
A file that semgrep reports an error for (a timeout or a parse error) is not checked for fewer findings, and `--update` keeps its count.
When you move a file to the SDK, lower its count in the baseline, or remove the line at zero.
Tests, migrations, Django admin, the model and its per-kind adapters (`posthog/models/integration/`) are outside the rule.
