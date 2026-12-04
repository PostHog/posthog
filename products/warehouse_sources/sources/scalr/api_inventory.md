# Scalr API inventory

The source uses the current v3 API at `https://<host>/api/iacp/v3/`.
All requests use a customer token with Bearer authentication and an account ID filter.
Connections use HTTPS. The host check rejects internal addresses under the shared cloud policy.
The source rejects redirects and reads page numbers from `meta.pagination.next-page`.

| Table              | GET path                                        | Required access                        | Key            | Sync                        | Partition    |
| ------------------ | ----------------------------------------------- | -------------------------------------- | -------------- | --------------------------- | ------------ |
| environments       | `/environments`                                 | Read environments in the account       | `id`           | Full refresh                | `created_at` |
| workspaces         | `/workspaces`                                   | Read workspaces in the account         | `id`           | Incremental on `updated_at` | `created_at` |
| runs               | `/runs`                                         | Read runs in the account               | `id`           | Full refresh                | `created_at` |
| users              | `/users`                                        | Read users in the account              | `id`           | Full refresh                | `created_at` |
| plans              | `/runs?include=plan`                            | Read runs in the account               | `id`           | Full refresh                | None         |
| cost_estimates     | `/runs?include=cost-estimate`                   | Read runs in the account               | `id`           | Full refresh                | None         |
| policy_checks      | `/runs?include=policy-checks`                   | Read runs in the account               | `id`           | Full refresh                | None         |
| tags               | `/tags`                                         | Read tags in the account               | `id`           | Full refresh                | None         |
| state_versions     | `/state-versions?filter[workspace]=<id>`        | Read state versions of each workspace  | `id`           | Full refresh                | `created_at` |
| account_users      | `/account-users`                                | Read account users                     | `id`           | Full refresh                | None         |
| resource_usages    | `/reports/resources`                            | Read resource usage reports            | `id`           | Full refresh                | None         |
| drifted_workspaces | `/reports/environments/<id>/drifted-workspaces` | Read drift reports of each environment | `workspace_id` | Full refresh                | None         |

Workspace requests use `sort=updated-at` and `filter[updated-at]=gte:<timestamp>` after the first sync.
Full refresh omits the time filter. Environment requests use `sort=created-at`.
The runs endpoint documents a creation filter but no update filter or sort parameter.
Runs use full refresh because a creation watermark would miss later status changes.
Users and state versions use `sort=created-at`. Neither route documents an account filter, so their requests send none.
Plans, cost estimates, and policy checks have only by-ID or per-run routes, so the source reads them from the `included` part of the run list.
Each of these rows gets a `run_id` column from the matching run relationship.
Tags use `sort=name`, because the route has no other sort and no time filter. Tags have no creation time, so the table has no partition.
State versions require a workspace filter, so the source lists the workspaces and then reads each one.
A workspace that returns 404 during this fan-out is skipped. A resumed fan-out skips the workspaces it finished.
State version requests are left out of HTTP sample capture, because the response holds the state file.
The source removes the base64 `state` attribute and the values of sensitive outputs, because they can hold secrets.

Account users use `sort=created-at` and the account filter. Their documented attributes have no creation time, so the table has no partition.
Resource usages use `sort=name`. The route documents no account filter, so the request sends none.
Drifted workspaces require an environment in the path, so the source lists the environments and then reads each one.
An environment that returns 404 during this fan-out is skipped.
The drift report rows are plain JSON objects without a JSON:API `id`, so the key is `workspace_id`.
The requests send `format=json` and `sort=workspace-name`.
The route documents only `application/json`, and the environments list is JSON:API, so this run sends `Accept: application/vnd.api+json, application/json`.
The API overview says that every list method returns `meta.pagination`, so drift pages use the same paginator.
The spec documents account users and resource usages as JSON:API resources with an `id` and a `type`.

The billing usage report (`/reports/billing`) is not a table.
Its rows have no ID and no period, and a required date range sets what each row counts.
The runs table holds the same run counts per workspace and period.

JSON:API attributes become columns with underscores. Relationship references remain in the `relationships` column.

The shared REST framework handles retries and stores page checkpoints through its resume hook.
Page pagination can shift when records change during a sync.
The API documents a limit of 500 requests per minute.

The public API returned a JSON:API 401 response without credentials.
Authenticated pagination, ordering, and timestamp filtering still need verification with a real account.

Sources:

- [API overview and version](https://docs.scalr.io/reference/overview-1)
- [Official OpenAPI specification](https://scalr.io/api/iacp/v3/openapi-public.yml)
- [Environment list](https://docs.scalr.io/reference/list_environments)
- [Workspace list](https://docs.scalr.io/reference/get_workspaces)
- [Run list](https://docs.scalr.io/reference/get_runs)
- [User list](https://docs.scalr.io/reference/get_users)
- [Plan](https://docs.scalr.io/reference/get_plan)
- [Cost estimate](https://docs.scalr.io/reference/get_cost_estimate)
- [Policy check list](https://docs.scalr.io/reference/list_policy_checks)
- [Tag list](https://docs.scalr.io/reference/list_tags)
- [State version list](https://docs.scalr.io/reference/list_state_versions)
- [Account user list](https://docs.scalr.io/reference/get_account_users)
- [Terraform resource usage list](https://docs.scalr.io/reference/list_terraform_resource_usages)
- [Drifted workspace list](https://docs.scalr.io/reference/list_drifted_workspaces_for_environment)
- [Billing usage report](https://docs.scalr.io/reference/list_billing_usage)
- [API tokens](https://docs.scalr.io/reference/api-tokens)
