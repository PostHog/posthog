# HogQL access controls

HogQL enforces access at different levels.
Level 0 is the multi-tenancy boundary and applies to every query. Levels 1 to 3 are access control (aka RBAC) on top of it.

0. **[Tenant isolation](#0-tenant-isolation-the-team_id-guard)** — every table read, keeping one team's rows out of another team's results.
   - Enforced when the query is printed to SQL.
   - Always on: a mandatory `team_id` filter on every table.
1. **[System tables](#1-system-tables)** — the `system.*` tables (dashboards, notebooks, error tracking issues, ...).
   - Enforced at schema build time and print time.
   - When denied: the whole table is removed from the schema and the query errors; individual denied objects are filtered out with a `WHERE` guard.
2. **[Warehouse tables and views](#2-warehouse-tables-and-views)** — `DataWarehouseTable` and `DataWarehouseSavedQuery` (views and materialized views).
   - Enforced at schema build time.
   - When denied: the table or view is removed from the schema and the query errors.
3. **[Property access control](#3-property-access-control)** — sensitive event and person properties (PII like email).
   - Enforced when the query is printed to ClickHouse SQL (AST transform, then printing).
   - When denied: values are masked to `NULL` or stripped from the JSON blob, with no error.

## 0. Tenant isolation: the `team_id` guard

PostHog's ClickHouse tables (`events`, `persons`, `sessions`, ...) are shared: one physical table holds the rows for every team, keyed by a `team_id` column.
Multi-tenancy therefore depends on every query being scoped to a single team.
HogQL guarantees this by injecting a mandatory `team_id = <context.team_id>` filter onto **every** table it reads that holds team data, so a query can never see another team's rows even if it tries.

This is enforced at the lowest level, at print time.
When the printer emits each table in a `FROM` / `JOIN`, `_ensure_team_id_where_clause()` adds the guard built by `team_id_guard_for_table()` (`posthog/hogql/printer/clickhouse.py`).
Because it's added during printing, query-supplied `WHERE` clauses and modifiers can't remove or widen it.
For `LEFT JOIN`s the guard goes in the `ON` clause instead of `WHERE`, so unmatched rows aren't dropped.

**Fail closed:** `team_id_guard_for_table()` raises `InternalHogQLError` if `context.team_id` is missing, so a query with no team never runs against shared data.
This level is independent of the ones below it: it never consults `UserAccessControl`, and doesn't require a user, only a team.

## Passing the user into HogQL

Levels 1 to 3 need to know who is querying.
They share one preloaded `UserAccessControl` instance and partition the query cache so a restricted user can never be served an unrestricted user's cached rows.

The user is threaded through `Database.create_for()` and `HogQLContext` (`posthog/hogql/context.py`):

```python
from posthog.hogql.query import execute_hogql_query

# The standard path: query runners pass the request user through
execute_hogql_query(query="SELECT * FROM system.dashboards", team=team, user=request.user)
```

```python
from posthog.hogql.database.database import Database

# Building the schema directly
database = Database.create_for(team=team, user=user, user_access_control=user_access_control)
```

`HogQLQueryRunner` and `QueryRunnerWithHogQLContext` (`posthog/hogql_queries/query_runner.py`) do this automatically when constructed with a user.
The MCP `execute-sql` tool goes through the same path (`posthog/api/query.py` runs queries as `request.user`).

**Fail closed:** if you forget to pass the user, all access-controlled system tables are removed (`_compute_system_table_access_decision` in `posthog/hogql/database/database.py` returns every scoped table as denied for `user=None`), and all warehouse tables/views are denied (`_is_warehouse_table_denied` / `_is_warehouse_view_denied` fail closed when `user_access_control is None`).
This is deliberate: if someone forgets to pass the user, the query fails outright and makes the mistake obvious, instead of silently falling back to a permissive "default access" that would leak data.
In practice the user is available anywhere system tables are queried; for user-initiated background work, see [contexts without a request user](#contexts-without-a-request-user).
`Database.create_for_posthog_tables`, the cheaper build for Python-built queries over built-in tables, has no user at all and removes every scoped and entitlement-gated system table up front without the access-control lookups, so it fails closed the same way.

## 1. System tables

System tables are Postgres-backed tables under the `system.` namespace, defined in `SystemTables` (`posthog/hogql/database/schema/system.py`).
They're primarily used by the MCP `execute-sql` tool for retrieval.

### Resource-level access

Each access-controlled system table declares an `access_scope` (e.g. `system.dashboards` → `"dashboard"`, `system.error_tracking_issues` → `"error_tracking"`).

At schema build time, `_compute_system_table_access_decision()` checks `UserAccessControl.access_level_for_resource(access_scope)` for each scoped table and removes denied ones from the schema (`Database._apply_system_table_access()`).

`system.data_deletion_requests` uses the dedicated `data_deletion` resource.
The resource defaults to no access for project members, while organization admins retain their standard highest access.
Admins can delegate resource-level access, but the table does not support per-request access rules.

Removed tables are tracked in `Database._denied_tables`, so referencing one raises a clear error instead of pretending the table doesn't exist — that way the user knows the table is there and can request access from an admin if they need it:

```text
You don't have access to table `system.error_tracking_issues`.
```

This is a `QueryError` (`posthog/hogql/errors.py`), so it's exposed to the user.

### Object-level access

Some resources support per-object access controls - dashboards, insights, notebooks, feature flags, experiments, surveys, error tracking issues, session recordings, etc.
For these, denied objects are filtered out of the results.

At print time the printer appends a guard that excludes the user's denied object IDs by primary key — effectively `WHERE <id> NOT IN (<denied ids>)`.
Child tables filter on the parent's FK — e.g. `system.dashboard_tiles` uses `access_control_id_field="dashboard_id"`.
A table whose rows can also be denied by a rule on another object overrides `PostgresTable.blocked_object_ids`.
`system.data_warehouse_tables` does this: it resolves each table through its source, as described in [how a table's access level resolves](#how-a-tables-access-level-resolves), so denying a source also hides its tables there.
A child table drops the creator exemption by default, because its rows carry no creator of the parent.
A child table that must keep it overrides `PostgresTable.creator_owned_object_ids`: `system.data_modeling_jobs` returns the views the reader created, so the creator of a denied view still sees its jobs.

When rows are filtered, the response carries a warning: "Results may exclude {resources} you don't have access to".

### Cohort membership

A cohort's members are readable only by a user who may query the cohort.
`posthog/hogql/cohort_access.py` lists those cohorts once per query through the authorization SDK and keeps the list on the `HogQLContext`.
The printer adds a `cohort_id` guard to the two membership tables, `raw_cohort_people` and `static_cohort_people`; `cohort_people` reads `raw_cohort_people`, so it inherits the guard.
`IN COHORT` in each `inCohortVia` mode, `cohort()`, and cohort filters all read those tables.
The guard does not cover `system.cohorts`, which still returns every cohort's definition, or the realtime-cohort tables `precalculated_events` and `precalculated_person_properties`.
An inlined cohort reads no membership table, so a cohort the user can't read is never inlined and reads its guarded stored rows instead.
A cohort the user can't read therefore has no members: `IN COHORT` matches nobody, `NOT IN COHORT` excludes nobody, and the response carries the usual warning.
A name that matches a cohort the user can read resolves to that cohort, and hidden cohorts with the same name don't make it ambiguous.
The response still carries the warning, because another user can resolve the same name to a different cohort.
A name that matches only cohorts the user can't read resolves to one of them without an error, so it has no members.
Notices never name a cohort the user can't read or give its ID.
The creator of a cohort keeps access to it, and org admins may query every cohort.
Unlike system tables, cohort membership fails open: a query with no user (cohort calculation, or a caller that forgets to pass the user), a shared link (`SharedLinkUser`), or a project secret API key (`SyntheticUser`) reads every cohort.
So the save-time gates (`denied_query_resources`) deny `cohort` when a query reads the members of a cohort that the publisher can't read.
A query reads them when it names a hidden cohort by id, names it by a name that any hidden cohort has, references a cohort that inlining may expand and whose definition reads a hidden cohort, or names `raw_cohort_people`, `static_cohort_people` or `cohort_people` while some cohort is hidden from the publisher.
Inlining may expand a cohort whenever the query's `inlineCohortCalculation` mode and the `inline-cohort-calculation` flag allow it, whatever the cohort's calculation speed, because a reader who compiles the query later can find the cohort fast enough.
This counts even when the publisher's own compile reads the cohort's stored rows.
A HogQL filter in such a definition, including an event filter of a behavioral filter, counts as a read of every cohort when it contains `IN COHORT`, `NOT IN COHORT`, a `matchesAction` call or a subquery, or doesn't parse, because the scan can't follow what it reads (`HogQLContext.inlined_hogql_may_read_cohort_membership`).
A behavioral filter on an action compiles the action's step filters into the definition, so the cohort filters and HogQL filters of those steps count the same way.
`find_cohort` and `inline_cohort_query` record the hidden cohorts in `HogQLContext.hidden_cohort_ids`, and the resolver records a membership table that the query text or the body of a view that isn't materialized names.
Code that reads membership for a cohort reference sets `JoinExpr.cohort_reference_read` with `mark_cohort_reference_reads`, and the resolver doesn't record a marked join.
A new membership read that code generates must be marked, or the gates refuse every query that uses it for a member with any cohort restriction.
A dashboard's filters and tile overrides apply to every tile, so the dashboard save and share gates also deny `cohort` for a cohort property filter or a cohort breakdown in them that reads a hidden cohort, and for the team's test account filters when a filter set turns on `filterTestAccounts` (`table_blocking_property_filters` with `check_cohorts`).
These gates read the filters through `DashboardFilter`, as the render does, so a cohort id that it coerces, such as `123.0`, counts as that cohort.
So a test account filter on a cohort that a member can't read stops that member from sharing an insight or dashboard that filters out test accounts.
A shared or subscribed dashboard renders each tile with the insight's variables keyed by the team's current variable ids, then the dashboard filters merged with the tile's overrides, then the dashboard's saved variable values (`dashboard_tile_renders` in `posthog/api/sharing_publish_gate.py`).
The share, add-insight, insight query and restore gates compile each tile that way, and saving new filters or variable values on such a dashboard compiles every tile with them, because a filter can name a variable.
Those saves compile the deleted tiles too, because a restore brings them back with the saved values. A save that changes only tile overrides compiles only those tiles.
`denied_query_resources` also compiles each insight query with its saved variables keyed by the team's current variable ids, as the insight serializer renders it, so a saved variable under a stale id can't hide the cohort it names.
A subscription that delivers only some tiles, or is paused, counts for the filters, tile overrides and variable values saves, for the dashboard restore, for an insight's bulk restore, and for the dashboard renders in the insight query gate, because its delivery applies the variables to each tile it renders.
The insight query gate also compiles the renders of the insight's deleted tiles, because a single tile undelete doesn't count such a subscription.
The add-insight gate, which a single tile undelete, move or copy also runs, runs when the dashboard is publicly shared or an active subscription delivers the whole dashboard. A paused subscription, or one that delivers only some tiles, doesn't trigger it.
A materialization run compiles a view's query with no user, so its table holds the members of every cohort the query reads.
So `assert_user_can_read_sql` (`posthog/rbac/query_access.py`), which every materialize, run and cadence request calls, refuses a query that reads a hidden cohort by the rules above.
The check compiles with the team's query modifiers, as the run does, so a team that forces cohort inlining is checked as inlining.
Enabling materialization on a HogQL endpoint runs the same check on the query that the endpoint's saved query stores.
An insight endpoint stores HogQL printed from the insight, and that text reads membership tables without the marks on generated reads, so the check runs on the compile that printed it.
The saved query serializer applies the same check to a query edit on a view that is materialized, that the edit makes materialize, or that a materialized view reads.
A run of a materialized view inlines the query of each upstream view that isn't materialized, so editing that upstream view changes what the table holds.
The check runs when the request is made, and the scheduled runs that follow do not repeat it.
A query edit and a materialize request take the same row lock: the edit rechecks its query when the locked view is materialized, and the enable is refused when the query changed after its read check.
A static cohort filled from a query runs that query as the cohort's creator. A static cohort filled from a feature flag needs view access to each cohort that the flag or its prerequisite flags name.
Another member may save that query only when no access rule changes what it reads for them: it reads no hidden cohort by the rules above, no other access rule drops rows, and no system table is read.

**Edge case:** object-level access does not override a resource-level deny in HogQL.
In the app UI you can open a specific dashboard you were granted access to even if the dashboard resource is denied for you; in HogQL the resource-level deny removes `system.dashboards` entirely, so the object grant doesn't help.
HogQL is intentionally more restrictive here, and it's a known limitation.

## 2. Warehouse tables and views

Gated by the `hogql-warehouse-access-control` feature flag (checked in `Database._fetch_sources`).

### Resource-level: the `warehouse_objects` umbrella

`warehouse_table` and `warehouse_view` both inherit from the umbrella resource `warehouse_objects` (`RESOURCE_INHERITANCE_MAP` in `products/access_control/backend/facade/user_access_control.py`).
Denying `warehouse_objects` for a user filters every warehouse table and view out of their schema at build time.

### Object-level: per-source, per-table, and per-view

A whole source can be restricted (e.g. Stripe, Zendesk, ...) by setting object access on the `external_data_source` resource.
Access can also be set on one specific table (`warehouse_table`) or view (`warehouse_view`).
There's UI for both in the SQL editor, under a table's or a source's "More" menu → "Access controls".

A denied table or view is dropped from the schema entirely, and its name lands in `_denied_tables` so queries get "You don't have access to table" instead of "Unknown table".
The deny checks are `_is_warehouse_table_denied` and `_is_warehouse_view_denied` in `posthog/hogql/database/database.py`.

### How a table's access level resolves

A table can be part of a source, so rules can exist at both levels.
`RESOURCE_FALLBACK_MAP` (`products/access_control/backend/facade/user_access_control.py`) resolves this by applying the most specific rule that exists:

1. This table
2. Its source
3. All tables and views (the `warehouse_objects` umbrella)
4. All sources (the `external_data_source` resource)
5. The built-in default from `default_access_level()`, which is `editor` for warehouse resources

So denying one source denies every table it syncs, but a rule on a specific table still beats it.
Tables with no source (self-managed, S3, manually linked) skip tiers 2 and 4, and views never resolve through a source.

The creator always keeps access: the object's `created_by` user resolves to the highest level regardless of explicit denies.
"Creator" here is the `created_by` on the object — for a view, whoever authored it; for a warehouse table, whoever created the row (for an externally synced source, the user who connected the source).

### Views vs materialized views

The two behave differently when the user has access to the view but not the underlying table:

- **View (non-materialized):** the view's HogQL is inlined and re-resolved at query resolution time — `Resolver.visit_join_expr` (`posthog/hogql/resolver.py`) parses `database_table.query` and walks it like user SQL.
  That nested lookup of the underlying table hits the denied schema and raises `You don't have access to table ...`.
  So if you can't query the table directly, you can't reach it through the view either.
- **Materialized view:** the view resolves straight to its backing `DataWarehouseTable` — a real table, so no re-resolution of the source query happens.
  Access is checked on the view object only, so this works even when access to the table used in the materialized view is denied.
  **This is the supported way to expose a subset of columns from a restricted table.**

### Contexts without a request user

Without a user, warehouse access control denies every warehouse table and view, so every caller needs one of these:

1. **User is on the request:** pass it through, as shown in [passing the user into HogQL](#passing-the-user-into-hogql).
2. **Background job acting for a user:** use the resource's `created_by`. Alerts evaluate as `alert.created_by` (`products/alerts/backend/evaluation/hogql.py`), exports render as `exported_asset.created_by` (`products/exports/backend/tasks/csv_exporter.py`).

   **Known limitation:** if that user has left the organization, the run fails and the error surfaces in error tracking.
   This is intentional for now. The plan is to check access when the resource is created, then run it with a bypass afterwards.
   Cache warming runs as the insight's creator, on the assumption that their access is the one most viewers of that insight share.
   Warming without access control would more often end in a cache miss.

3. **Trusted internal job with no user at all:** pass `bypass_warehouse_access_control=True` explicitly. Materialization workflows (`products/data_modeling/backend/temporal/`), insight cache warming, ducklake compilation (`posthog/ducklake/client.py`), and the web analytics team digest (`products/web_analytics/backend/weekly_digest.py`) use this path. Add a bypass only when the job has no acting user and its output has a separate access boundary.

```python
# Background materialization job: no user exists, so bypass explicitly.
execute_hogql_query(query=..., team=team, bypass_warehouse_access_control=True)
```

Data Modeling materialized views are project-owned. Refreshes do not run as `created_by` and do not inherit account, ticket, or object-level access. Data Modeling passes `allowed_system_tables` to declassify approved system tables into warehouse data. The allowlist accepts exact table names and denies every other system table. Warehouse-view permissions protect the materialized result. Billing entitlements still apply, and only userless database builds can use the allowlist.

4. **Public dashboards / notebooks / shared insights:** the viewer is anonymous, so queries run as `SharedLinkUser` (`posthog/shared_link_user.py`, built in `SharingViewerPageViewSet`).
   `Database.create_for` doesn't restrict any warehouse tables or views for a shared-link viewer; the access gate is at publish time instead.
   Enabling sharing requires editor-level access to the resource, so only someone who already has access can publish it.
   System tables stay fully denied for shared links — `readable_system_table_access_scopes()` returns an empty set.
5. **Project secret API keys:** these run as a `SyntheticUser` — `ProjectSecretAPIKeyUser` (`posthog/auth.py`) — which also isn't restricted on warehouse tables or views.
   That's intentional: a project secret API key is authorized by the scopes granted to the key, not by role-based access control.
   System tables are gated by the key's scopes via `readable_system_table_access_scopes()`.

## 3. Property access control

Hides sensitive event, person, and group properties (e.g. `email`) from query results.
Rules live in the `PropertyAccessControl` model (`products/access_control/backend/models/property_access_control.py`).

Property access control is a paid feature, available on the Enterprise plan: it needs the `PROPERTY_ACCESS_CONTROL` entitlement, and without it resolution short-circuits to no restrictions.
Rules that target a role also need the `ROLE_BASED_ACCESS` entitlement. Without it the resolver loads no roles for the user, so role rules are skipped.

### Enforcement: masking, not errors

Unlike levels 1 and 2, restricted properties do not error.
They're masked when the query is printed to ClickHouse SQL, so a restricted read is indistinguishable from a property that was never set (anti-enumeration):

- **Explicit reads** (`properties.email`) are replaced with `NULL`, and the resolver refuses to back them with a materialized column — `ClickHousePropertyResolver` in `posthog/hogql/transforms/clickhouse_property_resolution.py`.
- **Whole-blob reads** (`SELECT properties` or `SELECT *`) have the restricted keys stripped from the returned JSON via `JSONDropKeysPool(...)` — `ClickHousePrinter._maybe_apply_json_drop_keys()` in `posthog/hogql/printer/clickhouse.py`.
- **Unrestricted key reads** (`properties.$browser`, `JSONExtractString(properties, '$browser')`) read the stored String blob without `JSONDropKeysPool`, because dropping keys cannot change their value. A read keeps the mask when its key overlaps a restricted key by dot segment (`customer` against a restricted `customer.ssn`), or when the key is an integer position — `key_read_overlaps_restriction()` in `posthog/hogql/restricted_properties.py`.
- **Narrowed exports.** A subquery whose `properties` column is only read by key exports a map of those keys instead of the blob — `posthog/hogql/transforms/exported_properties.py`. On the legacy table each map value extracts its key from the masked blob. On native event JSON the resolver declines a key that overlaps a restriction, so the subquery exports the masked document — `stored_key_json_text()` in `posthog/hogql/transforms/clickhouse_property_resolution.py`.

Group restrictions retain their group type index, so a same-named property on another group type stays readable. The masking also applies to the Postgres-backed `system.groups.group_properties` field.

`system.property_definitions` leaves out the rows of a restricted property.
So does `system.property_definition_usage`, which holds how often queries used each property.
`app_metrics` stores those usage rows and does not return them, so it does not name a restricted property either.

Native event JSON keeps parsing diagnostics in `$unparseable_properties`, which can embed raw property values as a string. If an event or person property is restricted, the shared restriction resolver also restricts that class's diagnostic marker. Blob reads omit it, and direct or JSON-extraction reads cannot retrieve it. Unrestricted readers retain diagnostic access.

Native event JSON stores a flat dotted key such as `customer.ssn` under the path `customer%2Essn`, and a read of `customer%2Essn` returns the same value. Restricting a dotted event or person property therefore also restricts its `%2E` spelling.

Native reads of a parent containing restricted children use the masked JSON document instead of a raw subcolumn. This also covers multi-key `JSONHas` calls with computed keys. Unrestricted siblings remain readable.
A JSON function whose first key is computed per row reads the masked `properties` document, and the masked `temporary_properties` document on rows where the key names a moved property, so a restricted property stays unreadable through a computed key.

Person property restrictions also apply inside event `$set` and `$set_once` containers, including native `%2E` key spellings. Restricted values read as `NULL` and are removed from blob reads; unrestricted siblings stay readable.

The restriction set is loaded once per query in `prepare_ast_for_printing()` and cached per `(team_id, user_id)` for the request lifetime.

### Coverage is per table, not per column name

Both enforcement points ask `restricted_property_keys_for_table_type()` in `posthog/hogql/restricted_properties.py` which keys to mask, and it answers by matching the table's type.
A table whose type it does not recognize gets an empty set, which reads as "nothing is restricted here" rather than as an error.

Naming a column `properties` does not opt a table in.
The printer checks the column name against `RESTRICTABLE_JSON_BLOB_COLUMNS` before it consults the dispatch, so a new table can pass that check on the name alone and still return its blob unmasked.
A table that exposes person, event, or group properties has to be added to the dispatch when it is added to the catalog.

`posthog/hogql/test/test_restricted_properties.py` enforces this.
It restricts one distinctly named key per property class, walks the catalog, and asserts the exact keys the dispatch masks in every blob column it reaches, with the exempt blobs mapped to no keys at all.
The expected mapping is written out in the test rather than derived from `RESTRICTABLE_JSON_BLOB_COLUMNS`, so it holds the invariant in both directions: a table added to the catalog without a branch arrives masking nothing, and a column dropped from that set leaves its blob out of the walk entirely.
Because each class restricts its own key, a table dispatched as the wrong class, or a group blob dispatched to the wrong group index, comes back carrying another class's key instead of passing on a non-empty result.

The exemptions are name collisions: `accounts.properties` and `pg_embeddings.properties` do not contain event, person, or group properties.
`ai_events.properties` uses the same event-property rules as `events.properties`.
The hidden `events_with_flag_calls` table, which the flag-call union reads in place of `events`, uses them too.
Covering a table means moving it out of the exemptions and into the expected mapping, so neither list can keep a stale entry.

### Typed columns that mirror a property

Masking rewrites `properties.<key>` reads and strips keys from a JSON blob. It does not reach a physical column that holds a copy of the same value.
Several catalog tables expose such columns because reading them scans far less data than digging the value out of the blob: `events` exposes `$session_id`, `$window_id`, and `$group_0`..`$group_4`; `flag_evaluations` exposes `flag_key`, `response`, `session_id`, `request_id`, and `$group_0`..`$group_4`.
The web analytics dimensional tables `web_stats_dimensional_preaggregated` and `web_bounces_dimensional_preaggregated` copy event properties into dimension columns, such as `pathname` from `$pathname` and `country_code` from `$geoip_country_code`, and copy session properties that the sessions table builds from event properties, such as `utm_source` from `utm_source` and `entry_pathname` from `$current_url`.

`events`' mirror columns are not masked: restricting the property they mirror masks the blob read and leaves the column readable.
`flag_evaluations`, `ai_events`, and web analytics dimensional mirror columns are masked through `mirrored_properties_for_column()` in `posthog/hogql/restricted_properties.py`, consulted by `ClickHousePropertyResolver` in `posthog/hogql/transforms/clickhouse_property_resolution.py`.
The mapping is keyed by the stored column name, not the HogQL field name, so an expression field that reads a mirror column masks too: `flag_evaluations.response` reads the stored `response` column through `nullIf`, and the hidden `flag_evaluation_response` reads it bare, and both mask. The hidden `goe_N.key` on `flag_evaluations` reads the stored `$group_N` column through an expression field, and it masks too.
For AI columns, `AI_PROPERTY_TO_COLUMN` in `posthog/hogql/database/schema/ai_events.py` is shared with the query rewriter.
One rule for `$ai_input` masks both `events.properties.$ai_input` and `ai_events.input`, including nested reads such as `input[1].content`.
The hidden length fields `input_state_length` and `output_state_length` follow the rule of their state property, so a masked state also hides whether it exists.
The same rule applies when a filter or an aggregate reads the column.
A mirror of a dotted property masks when the property or any parent segment is restricted, so restricting `metadata` masks `mat_metadata_backend`, the mirror of `metadata.backend`.
Nested keys in an allowed AI payload are not separate event properties: a restriction on the event property `content` does not restrict `input.content`.
A dimensional session-level column follows the rule of the event property the sessions table reads, so restricting `utm_source` masks `utm_source` there. `entry_pathname` and `end_pathname` also follow `$pathname`, which the SDK derives from the same URL. The `sessions` table itself does not mask these columns, because HogQL does not enforce session property restrictions on any table.
That resolver rewrites a restricted mirror column to the same `Constant(value=None, type=StringType(nullable=True))` the source property lowers to, before the AST reaches the printer — so the mirror column and its source property are one AST node by the time comparisons and nullability are decided, not two independently masked spellings that could drift apart.
Covering `events`' remaining mirror columns, or a future catalog table's, means adding it to `_FLAG_EVALUATIONS_MIRRORED_COLUMNS`'s sibling mapping (or a new one `mirrored_properties_for_column` dispatches to) rather than a print-time patch.

### No user: default rules apply

When no user is present, only the team **default** rules apply instead of failing every query — see `get_restricted_properties_for_team()`.
There is the asymmetry with the warehouse access control, which bypasses entirely for shared links rather than applying a default; that may be aligned later.

### AI previews and summaries

Interactive AI reads retain the requesting user's property permissions. Online trace and session evaluations read full events
as project workflows, using an explicit property-access bypass and separate query cache keys. Generation evaluations keep
using the original Kafka event payload. Report result queries also run as project workflows.

Evaluation editors are trusted to configure project workflows with full inputs, even when their own property rules hide
some of those inputs. Evaluation RBAC controls authoring and access to stored reports; it is separate from AI Observability
RBAC. Source-property restrictions do not propagate to generated outputs. Configure separate property rules for evaluation
reasoning, report event content, and any sensitive outcomes. Event queries apply those rules to the generated properties,
while background report result queries explicitly bypass them. Stored report narratives and report delivery do not inherit
event-property rules, so configure report access, recipients, and channels for the intended audience. Inbox report summaries
are suppressed when the project has an event-property denial or a denial of access to the evaluation, including member and role rules.
See [evaluation access configuration](../../docs/internal/ai-observability-judge-inputs.md#run-history-and-reports).

Summary caches use the caller's current property restrictions, including cached titles and summaries read by PostHog AI.
When the caller has event-property restrictions, summaries generated from client-supplied data refetch the source with the caller's permissions.
For client-supplied events, omitted lookup dates use a window from one day before to one day after the event's `timestamp`.
Explicit `date_from` and `date_to` values take precedence; events without a valid timestamp keep the default lookup dates.
A refetch that finds no matching event or trace returns 404 without generating a summary from the supplied data.

## Query cache partitioning

`products.access_control.backend.facade.property_access` defines the shared restriction ordering and fingerprint.
Query, experiment-session, and summary caches use that ordering while preserving their existing serialized keys.

**The critical invariant:** if a query reads access-controlled tables, its cache key must include the user's restrictions.
Otherwise a denied user gets served an allowed user's cached rows.

The cache key is derived from `get_cache_payload()`:

- `QueryRunner.get_cache_payload()` adds named property restriction records, including the group type index, and a property-enforcement version when the user has property restrictions.
  Bump that version when tightening enforcement so a cached result cannot bypass the new masking rules.
- `AnalyticsQueryRunner.get_cache_payload()` adds `restricted_resources` (denied scopes) and `restricted_objects` (denied object IDs per scope) for levels 1 and 2.

Two things keep cache hit rates high:

1. **Feature gate:** if the organization doesn't have `AvailableFeature.ACCESS_CONTROL`, no resource/object restrictions exist, so nothing is added and the cache isn't partitioned by user at all.
2. **Scoped to queried tables:** `queried_access_controlled_resources()` (`posthog/hogql_queries/access_controlled_resources.py`) parses the query and returns only the access-controlled scopes it actually reads. Tables whose visibility depends on another scoped table add that dependency too. For example, `system.customer_tasks` adds `account` because its row predicate reads `system.accounts`. A plain **events or persons query shares one cache entry across all users**.

A query that may read cohort membership partitions on `cohort`: any string value that mentions a cohort, any actions node (a saved action can filter on a cohort), and enabled test-account filters that mention one. A team with a saved expression or a view link partitions every query on `cohort` when an expression, a link target, or any of its saved views mentions a cohort, because those definitions don't appear in the query. A child team's expressions come from its parent team. The scan also walks each HogQL query that a structured query holds.

Queries containing `matchesInsight` conservatively partition on all access-control scopes.
Function detection parses HogQL expression fields, including quoted function names, and ignores literal property values and request metadata.
It includes effective query modifiers and enabled project test-account filters, including those used by nested queries.
HogQLX query tags also partition on every scope because their expanded queries and saved filters are absent from the outer table scan.
Unknown resource sets still partition project keys by their readable scopes and real users by effective permissions, including default denials without explicit access-control rows.
The actor-query payload can reference resources through source filters, actions, or cohorts that the outer table scan does not expand.
This applies to raw HogQL and structured insight queries, including actor queries.
Saved action steps and cohort definitions reject insight selections and embedded query tags because their definitions are absent from the calling query's cache fingerprint.

When a run has no user but does read access-controlled resources, the fingerprint uses `restricted_resources: ["*"]` so it can never collide with a real user's cache, and synthetic principals partition on their readable scopes so a narrow token can't reuse a broader token's cached rows.

Hidden backing tables also contribute their parent scopes through `_TRANSITIVE_SYSTEM_TABLE_SCOPES`, even when they have no `access_scope` of their own.
Their parent predicates enforce row permissions, including creator exemptions; see [HogQL system table cache permissions](../../docs/internal/hogql-system-table-cache.md) before adding a separate junction-table guard.

## One preloaded `UserAccessControl` everywhere

`UserAccessControl` (`products/access_control/backend/facade/user_access_control.py`) bulk-fetches every access control row relevant to the user on the team in a single query (`_cached_access_controls`, covering team defaults, the user's membership, and the user's roles), then resolves all checks in memory (`access_level_for_resource`, `check_access_level_for_object`, `blocked_resource_ids_by_scope`, ...).

The same instance is reused across:

- **Schema filtering:** passed into `Database.create_for()`, warmed by `_compute_system_table_access_decision()`, stored as `database.user_access_control`.
- **Cache fingerprint:** `QueryRunnerWithHogQLContext.user_access_control` returns `self.database.user_access_control`, so the fingerprint and the schema strip resolve access from the same preloaded rows.
- **Print-time row guards:** `build_access_control_guard()` reads `blocked_resource_ids_by_scope` off the same instance.
- **API-level (viewset) access control:** `TeamAndOrgViewSetMixin.user_access_control` (`posthog/api/routing.py`) creates one instance per request, and dashboard rendering passes it down into each tile's query runner (`products/product_analytics/backend/presentation/insight.py`), so N insights share one access-control fetch.

When both access-control types are active, a query run makes just one query to `AccessControl` and one to `PropertyAccessControl`.
