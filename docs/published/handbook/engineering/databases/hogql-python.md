---
title: Writing HogQL queries in Python
sidebar: Handbook
showTitle: true
---

> ❗️ This guide is intended only for development of PostHog itself.
> If you're looking for documentation on writing HogQL (or SQL) queries, go to the [SQL](https://posthog.com/docs/sql) docs.

HogQL is our layer on top of ClickHouse SQL which provides nice features such as:

- Automatic person/group/etc property joins depending on the team/context
- Customisable database schema per team
- Flexible AST-powered templating language for building queries.

## Query templates

HogQL queries are built up from AST (Abstract Syntax Tree) nodes.

You can build the nodes yourself, or use the helpers `parse_expr` and `parse_select` to convert HogQL strings into AST nodes:

```py
from posthog.hogql import ast
from posthog.hogql.query import execute_hogql_query
from posthog.hogql.parser import parse_expr, parse_select

num_last_days = 2

stmt = parse_select(
    "select event, timestamp from events where {where} limit 100",
    {
        'where': parse_expr(
            'timestamp > interval {days} days',
            { 'days': ast.Constant(value=num_last_days) }
        )
    }
)

query_result = execute_hogql_query(query=stmt, team=team, query_type="used in logs")
query_result.results == [...]
query_result.columns == ['event', 'timestamp']  # might be useful if you select '*'
```

Few things to note:

- `parse_select` parses full `SELECT` queries while `parse_expr` parses any expression (`1+1` or `event` or even a subquery `(select 1)`). It's not possible to parse parts of a select query, such as `limit 10`.
- Placeholders like `{where}` are just nodes of type `ast.Placeholder(field='where')`. You can leave them in, and call `stmt = replace_placeholders(stmt, { where: parse_expr('1') })` later.
- We wrote one AST node ourselves: `ast.Constant(value=num_last_days)`. We did it to sanitize the value by make sure it's treated as a constant. We might simplify constants further (e.g. `parse_const` or just `{days: 2}`), but we're not there yet.

Placeholder expansion allows at most 1,000 placeholders and shares a five-second deadline across the query.
All placeholders also share a 64 MiB budget in Hog VM memory units, charged using each expression's peak stack usage, including temporary values.
This accounting is not a limit on Python process memory.
The `range()` builtin checks its result size against the remaining VM allowance before allocating the list.
Queries that exceed these limits fail during expansion; reduce the number or size of the placeholder expressions to stay within them.

Saved views allow at most 100 nested views and 1,000 expansions per compilation, including repeated references to the same view.
Their cumulative expanded SQL source is limited to 4 MiB (UTF-8), charged before each parse; this is not a Python memory limit.
Circular dependencies fail with a query error. Soft saves skip column inference but still validate view dependencies.
Query preparation shares a 60-second cooperative deadline across parsing, resolution, transformations, and printing.
AST visitors check the deadline while walking; native parser calls are checked when they return, rather than interrupted mid-call.

## Embedding text

`embedText(text, model)` requires string literals for both arguments and a team in the query context.
For example, use `embedText('example text', 'text-embedding-3-small-1536')`.
A missing or invalid model raises a HogQL `QueryError` that lists the valid model names.
Other argument validation failures also raise `QueryError`, so query APIs and AI SQL validation can expose them to the caller.

## Person query limits

Queries that join from `persons` apply their row limit after the join.
The persons V2 deduplication optimization only pushes a limit into the inner person scan when no join can filter or reshape those rows.

## Disabling projection optimization

Set `HOGQL_PROJECTION_OPTIMIZATION_ENABLED` to `false` in Django admin's instance settings to disable unused-column pruning and exported event-property narrowing for every project.
The setting defaults to `true` and overrides the `optimizeProjections` query modifier when disabled.
Workers pick up the change within about a minute; it affects newly compiled queries, not running queries or cached results.
Disabling these optimizations can increase query time and memory use. Set the instance setting back to `true` to restore the normal per-query behavior.

## Experimental count-query batching

`posthog.hogql.batch.CountBatchPlanner` builds an opt-in execution plan for a mapping of query IDs to HogQL strings.
It combines compatible `count()` and `count(column)` queries into conditional aggregates, then splits the output back into each query's rows, column names, and types.
Column counts accept unqualified columns and `properties.<key>` references and exclude null values.
Daily groups with no matching rows remain absent, but groups whose counted values are all null remain present with zero.
An empty ungrouped count remains one row containing zero.

Run it against the existing local PostHog database, from the repository root with the Python environment activated and the development services running:

```bash
set -a
source .env.services
set +a
DEBUG=1 PERSONHOG_ADDR=127.0.0.1:50052 python -m posthog.hogql.scripts.batch_demo --team-id 1
DEBUG=1 PERSONHOG_ADDR=127.0.0.1:50052 python -m posthog.hogql.scripts.batch_demo --team-id 1 --queries queries.json
DEBUG=1 python -m posthog.hogql.scripts.batch_demo --plan-only
```

Use your project's ID for `--team-id`; the runner never chooses a project implicitly.
Database execution combines queries only when the project-scoped backend feature flag `hogql-query-sharing` evaluates to `true`. Missing, disabled, or unavailable flag evaluation keeps queries separate. Local flag definitions must be available to the analytics SDK; this adapter does not fall back to remote flag evaluation.
Connections come from the normal Django settings, including `CLICKHOUSE_DATABASE` and `DATABASE_URL`.
The database runner uses the regular HogQL compiler with that project's schema and modifiers, then executes read-only ClickHouse queries.
It does not create tables or substitute event data. `SELECT *`, properties, joins, and other ClickHouse-backed HogQL queries execute separately when they cannot combine.
An event's time is `timestamp`; `properties.$timestamp` means a JSON property with that name, not the event's time. Browser properties normally use `properties.$browser`.
Query-level `SETTINGS` and direct warehouse connections are not supported by this adapter.

The CLI prints the plan, compares separate and combined results, and reports executions, rows read, and summed server time (including compiler lookups).
It displays up to ten result rows but compares the complete results. It does not inject the SQL editor's preview limit.
`--show-sql` prints compiled ClickHouse SQL. Execution errors include the failing query IDs and the underlying error.
Queries fail rather than return partial results at the configured limits: `--timeout` (15 seconds), `--max-result-rows` (1,000,000), 128 MiB result size, and 512 MiB query memory.
Concurrent ingestion, volatile expressions such as `now()` or `rand()`, and `LIMIT` without deterministic ordering can cause mismatches between successive executions; there is no shared snapshot.
These measurements are not whole-dashboard latency benchmarks.

To change the batch, pass `--queries <file.json>` with an object mapping query IDs to SQL:

```json
{
  "all": "SELECT count() AS n FROM events WHERE event = 'purchase' AND timestamp >= '2026-01-01' AND timestamp < '2026-01-08'",
  "chrome": "SELECT count() AS n FROM events WHERE event = 'purchase' AND timestamp >= '2026-01-01' AND timestamp < '2026-01-08' AND properties.$browser = 'Chrome'"
}
```

Choose bounds and events that exist in your project. The default database batch uses a broad fixed date range and includes a recent-events query that executes separately.

For an isolated fixture without application services, use `--synthetic` (and optionally `--rows 0` or `--container <name>`).
This mode substitutes a `system.numbers` fixture exposing `timestamp`, `event` (`purchase` or `signup`), `distinct_id`, and `properties.browser` (`Chrome` or `Firefox`), across January 1–7, 2026.
Its measurements demonstrate repeated work on generated data, not savings on application tables.

The combining rule accepts a single unaliased `events` source and either a total or `GROUP BY toDate(timestamp)` with the day selected.
Grouping and day ordering must match. Timestamp bounds may be absent, one-sided, overlapping, or disjoint; literal bounds retain their exact operators and timezone arguments inside each aggregate.
Each aggregate applies its own full filter. The shared scan reads the union of the original filters, with common conditions factored out for pruning.
Without a restricting filter, the scan can read the entire project; this is allowed, not a promise of a speedup.
Simple comparisons on event fields and properties are supported. Joins, other aggregates, arbitrary count expressions, relative time, CTEs, limits, settings, and unsupported expressions remain separate, with a reason in the plan.
Equivalent supported count queries share an aggregate even when their output aliases differ. Deduplication is structural, not a general SQL-equivalence proof; unsupported or volatile queries are not deduplicated.
When a batch group contains only duplicates, it retains the original `count` expression rather than rewriting to `countIf`, preserving ClickHouse's count optimizations.
`--max-group-size` bounds the distinct count/filter combinations in each group (default 8); duplicate outputs do not consume additional slots.

This is an experimental library and local playground, not a dashboard endpoint.
`BatchPlan.execute()` takes an execution callback; a future application adapter must preserve one team/access context and return complete, untruncated results.
Execution is sequential and errors propagate without automatic retries. Dashboard caching, deadlines, cancellation, and per-chart error handling are not implemented.
The optional synthetic SQL adapter is not the production HogQL compiler and must not be used to execute against application tables.

### Experimental aggregation sharing

`posthog.hogql.multi_query.MultiQueryPlanner` accepts an ordered registry of sharing rules and returns independent execution groups, per-consumer result routers, and rejection reasons. Rules operate on cloned ASTs and do not execute queries or manage caches. The existing count planner is available through `CountFusionRule`.

`SameAggregationTopNRule` combines pairs with identical input, projection, grouping, and `HAVING`, but different output rankings and limits. It computes the aggregation once, ranks each consumer in ClickHouse, and returns only the requested rows with routing metadata. Each limit must be a positive literal no greater than 1,000. Output aliases must match; ordering must reference selected outputs. It supports a conservative function allowlist over `events`, including expanded deterministic projection/filter subqueries. Opaque views, joins, relative time, windowed inputs, nested limits, offsets, `WITH TIES`, settings, and unknown functions remain separate. Grouping keys must be `event`, a date bucket of `timestamp` such as `toDate(timestamp)`, or expressions built only from those. Other groupings, including properties and raw timestamps, remain separate, because the shared query sorts every group where a separate query keeps only its top rows.

`BaseScanFusionRule` combines up to eight queries that read `events` in their innermost `SELECT`, such as the series of a trends insight. The innermost `SELECT` is either grouped and nested inside outer `SELECT`s, or a single ungrouped total. The queries must have the same read signature, grouping and table alias. Their innermost filters and aggregates may differ. The rule computes every aggregate in one materialized CTE, each with its own filter as an `-If` combinator, and each query reads its column from that CTE. A query only sees the groups where a row passes its own filter. ClickHouse computes a materialized CTE once only where every reference sits in one `SELECT`, so the queries are cross joined. Each query first packs its rows into one array of tuples, which keeps its column types and row order, so it must have a `LIMIT`, the executor's default page size, or a single aggregate row. The shared query sets `enable_materialized_cte`. Without that setting ClickHouse ignores `MATERIALIZED`, returns the same results and scans once per query. The innermost filter may test membership of a subquery with `IN` or `NOT IN`, as a cohort filter does, because that subquery does not depend on the scanned row. A `WHERE` in an outer `SELECT` keeps a query separate, because a materialized CTE stops ClickHouse from pushing that filter into the scan. The exception is a null check on a column that is never null, which removes no row. Trends with a breakdown have that check, so they share. Joins, sampling, other subqueries outside `FROM`, parametric aggregates, random functions, `HAVING` and limits in the innermost `SELECT` remain separate.

`SharedSubqueryRule` combines up to eight queries that read the same subquery through a single `FROM`, such as SQL tiles over one saved view. The queries may select, group and order its rows differently. The subquery must aggregate its rows, so that what stays in memory is no larger than what one query builds alone, and every column needs a distinct name. The rule computes the subquery once in a materialized CTE that keeps only the columns the queries use. A materialized CTE stops ClickHouse from pushing an outer filter into the subquery. So the `WHERE` directly over the subquery must be the same in every query and moves into the CTE, and a `SELECT` further out may not filter. A query with a join next to the subquery, `PREWHERE`, `HAVING`, a `WITH` clause, a set query or a random function runs separately. The rule uses the same shared statement as `BaseScanFusionRule` and runs after it.

Try the standalone comparison against local ClickHouse:

```bash
DEBUG=1 python -m posthog.hogql.scripts.batch_demo --sharing --synthetic --rows 1000000
DEBUG=1 python -m posthog.hogql.scripts.batch_demo --sharing --synthetic --rows 0
```

The generated fixture has a frequently called tool with few distinct users, so the two top-five rankings differ. Original queries execute concurrently, as do independent optimized groups. The comparison reports row/type equality, rows and bytes read for the synthetic source, summed server time, and client wall time. Local timings and generated-source byte counts are not production savings estimates. Add deterministic tie-breakers when comparing exact ordered results.

For existing local data, supply `--sharing --team-id <id> --queries <file.json>` using the same environment setup as above. This path calls `HogQLQueryExecutor.prepare_for_sharing()` before matching, resolving views, placeholders and output names without running the analytics. It returns a cloned logical AST so the shared query can be compiled with fresh parameter bindings. `--plan-only` does not connect to the database and therefore matches only the supplied syntax, without expanding saved views.

Every `SharingQuery` carries a caller-validated context key. Compiler preparation includes the request scope, principal/access context identity, team, effective settings/modifiers, workload and timezone. The key is a compatibility partition, not authorization or a persistent cache key. The caller must still validate permissions, use one consistent schema/time context, execute under that context, and reject truncated results. Inputs are limited to 32 queries by default.

`SharingQuery.sharing_enabled` defaults to `False`. Compiler preparation populates it from `hogql-query-sharing`; the planner excludes disabled inputs from every sharing rule. Synthetic fixtures and syntax-only planning explicitly opt in without consulting a project flag. They do not execute against application tables.

The standalone comparison propagates shared execution failures. It does not exercise dashboard caching, cancellation, or retries.

### Experimental dashboard integration

Authenticated dashboard refreshes can opt into shared execution behind `hogql-query-sharing`, checked by both the browser and backend. The flag is off by default. Public/shared dashboards, embedded placements, and refreshes outside 2–32 insight tiles keep the existing loading path.

The dashboard sends one streaming request with its effective filters and variable overrides. Up to four workers use the existing insight serializer and query runner, preserving per-insight permissions, cache keys, refresh modes, and rate limits. Cached tiles return without entering the planner. Eligible SQL queries wait up to 50 ms for a compatible partner; unsupported queries execute immediately. Matching is opportunistic within that window, not a global optimization across every tile.

The adapter supports the planner's same-aggregation top-N pairs and scalar `count()` / `count(column)` pairs. It removes positive pagination limits only from supported scalar counts, which always return one row. Paginated daily counts remain separate. SQL queries and trends series both reach the planner. SQL tiles that read the same subquery or saved view share it through `SharedSubqueryRule`. Trends series that read the same events rows share one scan through `BaseScanFusionRule`. Other insight types continue through their normal query runners.

Each tile streams as soon as it completes. A failed or incomplete shared query falls back to the original queries independently, and one tile's query error does not fail its siblings. A broken stream retries only undelivered tiles through the existing refresh path. Disconnecting or starting another refresh cancels queued work and requests ClickHouse cancellation for that batch.

Monitor `posthog_dashboard_sharing_executions_total` for separate executions, shared groups, and fallback groups. Sharing reduces duplicate work only when compatible, uncached queries meet during the matching window; it does not guarantee lower dashboard latency.

With the flag enabled, expand **Query sharing debug** below the dashboard filters to inspect the latest refresh. It shows participating tiles, sharing rules, reasons for separate execution and fallback, and cache hits. Work totals count measured ClickHouse queries, rows read, and summed execution time once per executing worker, including measured lookups and failed attempts. On older ClickHouse protocols, time falls back to client round-trip time. A shared execution is counted once, not once per consumer. Bytes read, dashboard wall time, and savings against a separate-execution baseline are not measured.

Diagnostics arrive progressively with tile results and stay in page memory, outside insight caches. Cancelled or interrupted refreshes show partial totals; normal-path retries and unfinished workers are not included. Refreshes outside the sharing batch size show why they used the normal path. The endpoint includes diagnostics only when requested with `debug=true`, limits execution details to 64 records per worker, and does not collect SQL text or query results in diagnostics. Sharing is within one dashboard refresh, not across dashboards.

## Pattern matching during query preparation

Expressions inside HogQL placeholders execute in the Python HogVM.
Its regex and LIKE functions and operators accept patterns up to 16,384 characters.
Larger patterns raise a `HogVMException`; shorten the pattern before matching.
Subject strings have no separate matching limit and use the VM's existing 64 MiB stack memory budget, so matching can process multi-megabyte response bodies.
These limits also apply to `extractRegex`, which still returns an empty string for invalid regex syntax.
Regex matching uses RE2 syntax, so backreferences and lookaround are unsupported.

SQL LIKE and ILIKE patterns sent to ClickHouse are not subject to these VM limits.
For non-nullable materialized columns, patterns above 16,384 characters skip the optional sentinel-based rewrite and use the normal property read.

## ClickHouse query errors

HogQL query API errors include metadata diagnostics with the same `values` bindings used for execution.
A missing column reports that column's error even when the query contains placeholders.
When a field name matches multiple sources, the SQL editor highlights the field and lists the qualified names you can use. Give unnamed subqueries an alias to qualify their fields.

The query API and `execute-sql` translate ClickHouse failures using the numeric driver code.
For a query that a caller can correct, set `ErrorCodeMeta.user_safe` in `posthog/errors.py` to an explanation and a concrete SQL change.
For an internal failure, add guidance to `INTERNAL_CH_ERROR_USER_MESSAGES` when the code identifies a recovery step.
The default response gives support the registered error name or, for a newer code, its number.
Query polling can reconstruct this guidance from the stored error code.
For incompatible operands, the SQL editor reports the comparison operator and both input types when ClickHouse identifies them.
Use `toTypeName(expression)` in a separate SELECT to inspect an input's type.

ClickHouse can append generated SQL, storage URLs, settings, and source values to any server exception.
Build public explanations from fixed text. When adding context, use caller-visible query metadata or a bounded set of known values.
Keep the original exception available for error reporting and preserve importable exception classes that callers catch for recovery.

## AST nodes

If you want more control, you can build the AST nodes directly. The same query above can be written as:

```py
from posthog.hogql import ast
from posthog.hogql.query import execute_hogql_query
from posthog.hogql.parser import parse_expr

num_last_days = 2

stmt = ast.SelectQuery(
    select=[ast.Field(chain="event"), ast.Field(chain="timestamp")],
    select_from=ast.JoinExpr(table=ast.Field(chain=["events"])),
    where=parse_expr(
        "timestamp > interval {days} day",
        { 'days': ast.Constant(value=num_last_days) }
    ),
    limit=ast.Constant(value=100),
)

query_result = execute_hogql_query(query=stmt, team=team, query_type="used in logs")
query_result.results == [...]
query_result.columns == ['event', 'timestamp']  # might be useful if you select '*'
```

You can mix and match `parse_expr` and `ast` nodes as you please. The example above _still_ took a shortcut for the where clause because it was easier to write.

Pass compiled ClickHouse SQL and `HogQLContext.values` together to the database client. The printer reserves `%(name)s` placeholders for values and rejects percent signs in identifiers. Do not apply brace formatting to compiled SQL: braces are valid identifier characters and must remain literal after authorization.

For trusted SQL templates passed to the Temporal `ClickHouseClient`, distinguish the layer that consumes each placeholder:

| Purpose              | Plain Python string | Python f-string source | Consumed by                                             |
| -------------------- | ------------------- | ---------------------- | ------------------------------------------------------- |
| Client-bound value   | `%(name)s`          | `%(name)s`             | `prepare_query`, after SQL value escaping               |
| Server-bound value   | `{name:Type}`       | `{{name:Type}}`        | ClickHouse, using the HTTP `param_name` parameter       |
| S3 partition marker  | `{_partition_id}`   | `{{_partition_id}}`    | ClickHouse                                              |
| Empty JSON object    | `'{}'`              | `'{{}}'`               | Neither; SQL string data                                |
| Literal percent sign | `%%`                | `%%`                   | `prepare_query`, when the parameter mapping is nonempty |

An f-string consumes one brace-escaping layer in its source. It does not reinterpret braces inside an interpolated string. `string.Template` substitutes `$name` and leaves braces unchanged. If a trusted template uses `.format()`, that call also needs its own brace escaping. Count these construction steps separately from database binding; do not halve braces across a query indiscriminately.

## Snowflake date formatting

For direct Snowflake queries, `formatDateTime` requires a literal format string and translates supported strftime specifiers into Snowflake format elements.
The printer binds the translated format as a query parameter, preserving literal quotes and backslashes in the parameter value.
Pass the printed SQL and `HogQLContext.values` together to the database driver.

## Database schema and features

Built-in tables also accept the `posthog` namespace, such as `SELECT id FROM posthog.persons` and `SELECT count() FROM posthog.groups`.
Explicit aliases work with these names, for example `SELECT p.id FROM posthog.persons AS p`.

Trusted internal ASTs can set `JoinExpr.table_schema` to bind a table without adding it to the public catalog.
User SQL still resolves tables through the catalog. Never bind table names taken from user expressions.

The HogQL database schema is in flux. You will soon be able to explore it in the [PostHog app itself](https://github.com/PostHog/posthog/pull/14591).

The most up to date resource is [hogql/database.py](https://github.com/PostHog/posthog/blob/master/posthog/hogql/database.py) on Github. At the time of writing, these tables were available:

```python
class Database(BaseModel):
    # Users can query from the tables below
    events: EventsTable = EventsTable()
    persons: PersonsTable = PersonsTable()
    person_distinct_ids: PersonDistinctIdTable = PersonDistinctIdTable()
    session_recording_events: SessionRecordingEvents = SessionRecordingEvents()
    cohort_people: CohortPeople = CohortPeople()
    static_cohort_people: StaticCohortPeople = StaticCohortPeople()
```

Some tables have some fields that are actually "lazy tables". When accessed they will add a join to the table. The events table is such an example:

```python
class EventsTable(Table):
    uuid: StringDatabaseField = StringDatabaseField(name="uuid")
    event: StringDatabaseField = StringDatabaseField(name="event")
    properties: StringJSONDatabaseField = StringJSONDatabaseField(name="properties")
    timestamp: DateTimeDatabaseField = DateTimeDatabaseField(name="timestamp")
    team_id: IntegerDatabaseField = IntegerDatabaseField(name="team_id")
    distinct_id: StringDatabaseField = StringDatabaseField(name="distinct_id")
    elements_chain: StringDatabaseField = StringDatabaseField(name="elements_chain")
    created_at: DateTimeDatabaseField = DateTimeDatabaseField(name="created_at")

    # lazy join that joins in the person_distinct_ids table when accessed. The join is described
    # as plain data: a resolver tag naming a join recipe in `lazy_join_registry.RESOLVERS`.
    pdi: LazyJoin = LazyJoin(
        from_field=["distinct_id"], join_table=PersonDistinctIdsTable(), resolver=PERSON_DISTINCT_IDS
    )
    # person fields on the event itself
    poe: EventsPersonSubTable = EventsPersonSubTable()

    # These are swapped out if the user has PoE enabled
    person: FieldTraverser = FieldTraverser(chain=["pdi", "person"])
    person_id: FieldTraverser = FieldTraverser(chain=["pdi", "person_id"])
```

If you access `pdi.person.properties.$browser`, we make a join via `persons` (this is a HogQL table name, not ClickHouse name). We do a bunch of `argmax` magic in the join, and inline all accessed properties within the subquery for performance. For the user, it looks just like simple property access.

If you access `poe.properties.$browser`, we will actually access the field `person_properties` on the events table.

In practice, you should avoid both and access `person.properties.$browser`, which will choose the right approach for you.

A `FieldTraverser` can use `..` to reach its parent table, followed by the target field.
The resolver raises a `QueryError` if there is no parent or if the chain ends at `..`.

Direct reads of custom properties on `posthog.ai_events` use their event property definitions for Boolean, numeric, and DateTime conversions, as `events` does.
Properties mapped to native String AI columns and unconverted Duration values stay strings.
Direct property aliases in subqueries and CTEs expose their converted types.
CTE comparisons on untyped person and group aliases use the original field even when another column changes type.
Type inference also sees those converted types in `UNION ALL` projections and in direct arguments to `coalesce` and `ifNull`.

On `posthog.ai_events`, direct property reads keep their stored strings in string-compatible `if` and `CASE` branches and in aggregates such as `any` and `max`.
For numeric ordering, use an explicit conversion such as `max(toFloat(properties.score))`. A CTE column that already carries a converted type keeps that type through these expressions.

`LIKE`, regex functions such as `match`, and other string-only functions can raise ClickHouse error 43 (`ILLEGAL_TYPE_OF_ARGUMENT`) when a property definition converts their input to another type.
Use `toString(properties.score)` when a string comparison or function should read the converted value as text.

When HogQL compiles to ClickHouse, `toFloatOrZero` and `toIntOrZero` stringify inputs HogQL identifies as non-strings. For example, `toIntOrZero(3.5)` parses `'3.5'` and returns `0`.
Two-argument `toFloatOrDefault` and `toIntOrDefault` keep native numeric inputs, including decimal truncation for integer conversions.

On the native JSON events table, HogQL compares non-empty string constants directly with declared String paths and casts Dynamic paths to Nullable(String) for properties with String or unknown definition types.
This keeps equality and membership predicates visible to the JSON skip index without failing on mixed scalar types.
An equality or inequality between a Boolean constant and a String or untyped property compares with the string `'true'` or `'false'`, because ClickHouse cannot compare text with a Boolean.
The legacy table does the same only for an equality on a key it keeps in a property-group map, and fails on the other forms.
Numeric and Boolean properties on the native table compare as text when a string literal cannot be converted to the property's definition type, including the empty string and text that starts with `[` or `{`.
Boolean literals keep ClickHouse's case-insensitive spellings, including yes/no, on/off and enable/disable.
DateTime property definitions keep their conversions when compared with strings, for both event and person properties; only a comparison with the empty string alone compares as text, and an `IN` list that also holds dates keeps the conversion.
Boolean conversion reads the native path directly because object and array text cannot match `true` or `false`; numeric conversions already read native paths directly.
The native table stores every object and array as a string of JSON text with no whitespace and with the keys of every object sorted.
Two events that hold the same object therefore hold the same string, so grouping by the property or comparing it compares the content.
A single-property read returns that text, and a constant starting with `[` or `{` compares with it like any other constant.
A read of a value inside an object or an array extracts it from the property's text, as the legacy table extracts it from the raw document.
`IS NULL` and `IS NOT NULL` on a String or untyped property test the path without reading its value.
Whole-document reads put each stored object and array back and still remove declared defaults.
A string that is a valid JSON object or array reads as that object or array, because nothing records whether the cleaner stored it or the SDK sent that text.
`toJSONString(properties)` serializes that rebuilt text, as the legacy table serializes its stored text, so it returns the document as a quoted JSON string on both tables.
An empty property name uses a bound `getSubcolumn` call because ClickHouse rejects empty SQL identifiers.
A JSON function on the native `properties` column needs JSON text, and rebuilding the whole document as text from every path is the slowest way to get it.
A call with a constant first key, such as `JSONLength(properties, 'details')`, serializes only that key's value and runs the function on it. This includes calls through `toString(properties)` and keys stored among the temporary properties.
A call with more path after the first key, such as `JSONExtractString(properties, 'details', 'name')`, runs on the stored text of that key.
String, floating-point and Boolean extraction skip the serialization as well: they read the native value and apply the function's conversion and missing-value rules, independently of property-definition types. A stored floating-point value keeps the parser for string extraction, because JSON number formatting decides the result. It reads as false for Boolean extraction and as `Double` for `JSONType`, because the serialized form of an integral value is an integer token.
Integer extraction keeps ClickHouse's JSON parser on the serialized value, because its coercion rules cost more SQL than the parse saves.
`JSONHas` with a constant first key reads the stored value as well, also through `toString(properties)`, except after grouping, where it still rebuilds the whole document.
A key computed per row and a call with no key rebuild the whole document for every row they read.
So does a call whose document carries an alias, such as `JSONHas(properties AS p, 'plan')`, because the rest of the query can read the whole document as `p`.
On the native table HogQL therefore rejects a calculation on the whole document: a filter, a sort key, DISTINCT, an aggregate, or a function such as `toString(properties)`, a JSON function with no key, a JSON function with a key computed per row and a JSON function whose document carries an alias.
A query can still return the document: as a column, under an alias or inside a tuple, and through a subquery, a CTE, a view or `UNION ALL`.
The check follows the document through aliases, tuples and subqueries.
A calculation in the select around a subquery that returns the document is rejected as well, and so is a column number in ORDER BY or LIMIT BY that points at the document.
`may_calculate_on_whole_document` decides which queries are rejected: a query whose request recorded an access method other than a shared link, which is a personal API key, a project secret key that calls an endpoint, an OAuth token or another access token, and a PostHog AI query.
The sender of such a query gets the error back and can rewrite the query.
Every other query is allowed.
A person in the app or on a shared link runs a query a few times and sees the result.
A job that runs unattended, such as a batch export, an alert check, a view build or a subscription delivery, would stop working with nobody there to read the error, so a query with no sender is allowed as well.
A project in the feature flag `new-events-table-whole-properties-calculations` is exempt from this check, once each process has loaded a definition of the flag that includes the project.
Staff add a project to the flag's release conditions, by the group properties `id` and `region`, when its queries have to keep running, and each listed project runs them at the native table's higher cost.
A query that a test compiles directly has no sender, so a test of the rejection tags its query as an API-key query with `tags_context`.
Grouping keys and expressions evaluated after grouping use the general property reader so conversions reference the same expression as GROUP BY.
This includes window inputs, HAVING, ORDER BY and LIMIT BY; ordinary aggregate inputs and row-level predicates retain direct-path optimizations.
A JSON function with a constant first key reads the stored value after grouping, as it does before grouping, when its result depends on the stored type or on the content of an object or array.
The key's text cannot give that result, because it reads a Bool, a number, an object and an array as a string.
The extraction of one key as a string, an integer or a float returns the same result from the text, so it keeps the general reader.
A function that reads the stored value is valid after grouping only inside a grouping key, as on the legacy table, where it reads the `properties` column.
A whole properties document cannot be a grouping key: HogQL rejects `GROUP BY properties` on both events tables, whether the document is named directly, by select-list position, through an alias, inside a tuple key, under GROUP BY ALL, or as a column of a subquery, CTE, view or union.
The native table reads a key as a subcolumn, which ClickHouse does not accept as a function of the grouped document, so a key read after `GROUP BY properties` works on the legacy table only; rejecting the key everywhere keeps a query from changing behavior at the switch.
Group by the keys the query reads, or by `uuid` for one row per event; an expression over the document such as `toString(properties)` is not rejected as a grouping key on the legacy table, and the native table rejects it like any other function on the document.
When a join constraint needs a lazy join of the joined events table, HogQL wraps that table in a subquery and the outer query reads the subquery's columns.
The subquery exports the columns, lazy-join fields and property keys the outer query reads, found by their resolved table binding rather than by alias text.
A property key is exported as its stored value and the outer read keeps its own conversion, so a Numeric definition and an explicit string parser read the same export.
A key that a JSON function parses, as in `JSONExtractRaw(t.properties, 'key')`, is exported as its JSON text instead, so an object or an array is not quoted a second time.
A user-written `toJSONString(t.properties.key)` exports the JSON text for a key without a property definition and the stored value for a key with one, so the definition's conversion applies before the serialization as in a direct read.
In the clauses of a grouped query that run after grouping, the select list, `GROUP BY`, `HAVING` and `ORDER BY`, every key is exported as its stored value, because a direct read there serializes the value too, and a `GROUP BY` key then shares its column with the serialized read of the same key.
A key under a JSON function that reads the stored value after grouping is exported as its JSON text there too.
The whole `properties` document is exported only where the outer query reads it whole, and each wrapped table decides this on its own.
Raw SQL property readers return the stored text, so they do not depend on ClickHouse's `output_format_json_escape_forward_slashes` setting.
Native queries disable forward-slash escaping so a rebuilt document retains `/`.

Add new tables and fields as needed! Just make sure each table has a `team_id` column.

Internal marketing queries can read cached session dimensions from `posthog.web_sessions_dimensional_preaggregated`.
Rows include a precompute job ID and the person ID at computation time; readers must resolve current identities separately.
