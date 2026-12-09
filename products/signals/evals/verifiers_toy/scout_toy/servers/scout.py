"""Per-rollout tool server: one world's events in an embedded ClickHouse, behind `execute-sql` and `scout-emit-report`.

The table and the property access follow PostHog's SQL (`events`, `properties.$browser`), so a query written
here reads like one written against a real project. The engine is plain ClickHouse with a small rewrite in
front, not HogQL: person joins, `sessions`, actions, cohorts and the HogQL-only functions are absent. Of PostHog's
`system.*` tables every one exists with its real columns, from `system_catalog.json`, a snapshot of
`SystemTables` in `posthog/hogql/database/schema/system.py`. Four hold rows: `system.event_definitions`,
`system.property_definitions`, and `system.information_schema.tables` and `.columns`. Per world it also fills the
scout's own tables (`scout_configs`, `scout_runs`, `scout_run_emissions`, `scout_scratchpad`), `inbox_reports`,
the error tracking issue tables and the rows the world plants (a feature flag, a warehouse source and its sync
jobs). The rest are empty.
"""

import re
import json
from datetime import datetime, timedelta
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import verifiers.v1 as vf
from chdb import session as chdb_session

from scout_toy.worlds import catalog, synthesizer

EVENTS_COLUMNS = "uuid, event, timestamp, distinct_id, person_id, properties"
MAX_ROWS = 100
MAX_CELL_CHARS = 300
MAX_ERROR_CHARS = 600
# PostHog's `system.*` tables live in a database of their own, because the engine's `system` holds its internals.
SYSTEM_DATABASE = "posthog_system"
INFORMATION_SCHEMA_DATABASE = "posthog_information_schema"

# PostHog types as the engine stores them. Every catalog column is nullable, because most tables stay empty
# and the filled ones set only some columns.
_ENGINE_TYPES = {
    "Integer": "Nullable(Int64)",
    "Float": "Nullable(Float64)",
    "Decimal": "Nullable(Float64)",
    "Boolean": "Nullable(Bool)",
    "UUID": "Nullable(UUID)",
    "DateTime": "Nullable(DateTime64(6, 'UTC'))",
    "Date": "Nullable(Date)",
    "Array": "Array(String)",
}
_EVENTS = {
    "name": "events",
    "description": "Every event the product captured, one row per event.",
    "columns": [
        {"name": "uuid", "type": "UUID", "engine": "UUID", "description": "Unique id of the event."},
        {"name": "event", "type": "String", "engine": "String", "description": "Event name, for example $pageview."},
        {"name": "timestamp", "type": "DateTime", "engine": "DateTime64(6, 'UTC')", "description": "When it happened."},
        {"name": "distinct_id", "type": "String", "engine": "String", "description": "The id the SDK sent."},
        {"name": "person_id", "type": "UUID", "engine": "UUID", "description": "The person the event belongs to."},
        {"name": "properties", "type": "JSON", "engine": "String", "description": "Read a key as properties.$browser."},
    ],
}
# Every table the scout can query: `events`, then PostHog's whole `system.*` catalog from a snapshot of its
# schema (see the module docstring). The tables are created from this list and `system.information_schema`
# reports it, so the two cannot disagree.
CATALOG = [_EVENTS, *json.loads(Path(__file__).parent.parent.joinpath("system_catalog.json").read_text())]
# The snapshot types these as expressions. They are booleans, and a scout filters on them as booleans.
_BOOLEAN_COLUMNS = frozenset({"deleted", "active", "paused", "enabled"})


def _engine_type(column: dict) -> str:
    if column["type"] == "Expression" and column["name"] in _BOOLEAN_COLUMNS:
        return _ENGINE_TYPES["Boolean"]
    return column.get("engine") or _ENGINE_TYPES.get(column["type"], "Nullable(String)")


def _engine_name(name: str) -> str:
    """Where the engine keeps a table: its own `system` database holds its internals."""
    if name.startswith("system.information_schema."):
        return f"{INFORMATION_SCHEMA_DATABASE}.{name.removeprefix('system.information_schema.')}"
    return f"{SYSTEM_DATABASE}.{name.removeprefix('system.')}" if name.startswith("system.") else name


def _schema(name: str) -> str:
    """The `table_schema` and `table_type` PostHog reports for a table."""
    if name.startswith("system.information_schema."):
        return "information_schema"
    return "system" if name.startswith("system.") else "public"


_STRING_VALUE = """replaceRegexpAll(nullIf(nullIf(JSONExtractRaw({column}, '{key}'), ''), 'null'), '^"|"$', '')"""
_NUMERIC_VALUE = "JSONExtract({column}, '{key}', 'Nullable(Float64)')"

# One pass over the query. A string literal is matched whole and returned unchanged, so text inside quotes is
# never rewritten; `properties['key']` is tried first because it holds a literal of its own.
_TOKEN = re.compile(
    r"""
    (?P<property>
        (?<![\w.`])(?:(?P<qualifier>[A-Za-z_]\w*)\s*\.\s*)?properties\s*
        (?:\[\s*'(?P<bracket>[^'\\]+)'\s*\]|\.\s*(?:`(?P<quoted>[^`]+)`|(?P<bare>\$?[A-Za-z_][\w$]*)))
    )
    |(?P<literal>'(?:[^'\\]|\\.|'')*')
    |(?P<system>(?<![\w.`])system\s*\.\s*(?P<information>information_schema\s*\.\s*)?(?=\w))
    |(?P<clock>\b(?:now|today|yesterday)\s*\(\s*\))
    """,
    re.VERBOSE,
)
# The engine can read local files and the network through table functions; the project is one table.
_FORBIDDEN = re.compile(
    r"\b(?:file|url|s3\w*|remote\w*|cluster\w*|executable|python|mysql|postgresql|sqlite|mongodb|redis|hdfs|"
    r"azureBlobStorage\w*|gcs|jdbc|odbc|input|deltaLake\w*|iceberg\w*|hudi\w*|icebergS3|merge|loop)\s*\(|"
    r"\binto\s+outfile\b|\bformat\s+\w+\s*;?\s*$",
    re.IGNORECASE,
)


SCOUT_SKILL = "signals-scout-general"
_STAMP = "%Y-%m-%d %H:%M:%S.%f"


class ScoutState(vf.State):
    reports: list[dict[str, str]] = []
    edits: list[dict[str, str]] = []
    memory_writes: list[str] = []
    memory: list[dict[str, object]] | None = None
    """The scratchpad after the run's last write, or None when the run wrote nothing."""
    queries: int = 0
    read_scratchpad: bool = False


def seeded_id(world_name: str, kind: str) -> str:
    """The id of a seeded row. The task's answer key derives the covering report's id the same way."""
    return str(uuid5(NAMESPACE_URL, f"{world_name}:{kind}"))


class QueryRejected(Exception):
    pass


def numeric_keys(events) -> frozenset[str]:
    """Property keys whose values are numbers. PostHog types these, so SQL reads them as floats."""
    return frozenset(
        key
        for event in events
        for key, value in event.properties.items()
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    )


def to_clickhouse(query: str, anchor: datetime, numeric: frozenset[str]) -> tuple[str, dict[str, str]]:
    """Rewrite PostHog-style SQL for the engine. Returns the SQL and the generated expressions by property key."""
    statement = query.strip().rstrip(";").strip()
    without_literals = _TOKEN.sub(lambda m: "''" if m.group("literal") else m.group(0), statement)
    if not re.match(r"(?is)^\s*(?:select|with)\b", statement) or ";" in without_literals:
        raise QueryRejected("Only a single SELECT statement is supported.")
    if _FORBIDDEN.search(without_literals):
        raise QueryRejected("Table functions and output clauses are not available. Query the `events` table.")
    expressions: dict[str, str] = {}
    clock = {
        "now": f"toDateTime('{anchor:%Y-%m-%d %H:%M:%S}', 'UTC')",
        "today": f"toDate('{anchor:%Y-%m-%d}')",
        "yesterday": f"(toDate('{anchor:%Y-%m-%d}') - 1)",
    }

    def replace(match: re.Match[str]) -> str:
        if match.group("literal"):
            return match.group(0)
        if match.group("system"):
            return f"{INFORMATION_SCHEMA_DATABASE if match.group('information') else SYSTEM_DATABASE}."
        if match.group("clock"):
            return clock[match.group("clock").split("(")[0].strip().lower()]
        qualifier = match.group("qualifier")
        if qualifier and qualifier.lower() in ("person", "persons", "group", "session"):
            raise QueryRejected(f"`{qualifier}.properties` is not available here. Use event properties.")
        key = match.group("bracket") or match.group("quoted") or match.group("bare")
        column = f"{qualifier}.properties" if qualifier else "properties"
        template = _NUMERIC_VALUE if key in numeric else _STRING_VALUE
        escaped = key.replace("'", "\\'")
        # The engine names a result column without the table alias, so that is the form to map back.
        expressions[template.format(column="properties", key=escaped)] = key
        return template.format(column=column, key=escaped)

    return _TOKEN.sub(replace, statement), expressions


class Project:
    """One world's events in an embedded ClickHouse session."""

    def __init__(self, world_name: str, anchor: str, now: str | None = None, prior: dict | None = None) -> None:
        """`anchor` is where the world's history ends. `now` is the day of this run: an earlier `now` hides
        the events and the seeded rows after it. `prior` is what the scout's previous run in this episode left.
        """
        spec = next(s for s in catalog.WORLDS if s.name == world_name)
        world = synthesizer.synthesize_world(spec, datetime.fromisoformat(anchor))
        self.anchor = datetime.fromisoformat(anchor)
        self.now = datetime.fromisoformat(now) if now else self.anchor
        self.prior = prior
        events = [e for e in world.events if e.timestamp < self.now]
        self.numeric = numeric_keys(events)
        self.session = chdb_session.Session()
        for database in (SYSTEM_DATABASE, INFORMATION_SCHEMA_DATABASE):
            self.session.query(f"CREATE DATABASE {database}")
        for table in CATALOG:
            fields = ", ".join(f"`{c['name']}` {_engine_type(c)}" for c in table["columns"])
            # Memory, not MergeTree: over a hundred of these are created per rollout and most stay empty.
            engine = "MergeTree ORDER BY (event, timestamp)" if table["name"] == "events" else "Memory"
            self.session.query(f"CREATE TABLE {_engine_name(table['name'])} ({fields}) ENGINE = {engine}")
        self.world_name = world_name
        exception: dict[str, object] = {}
        if world.exception is not None:
            exception = {
                "$exception_issue_id": seeded_id(world_name, "issue"),
                "$exception_types": [world.exception.type],
                "$exception_values": [world.exception.value],
                "$exception_fingerprint": world.exception.fingerprint,
            }
        rows = "\n".join(
            json.dumps(
                {
                    "uuid": str(uuid5(NAMESPACE_URL, f"{world_name}:{index}")),
                    "event": e.event,
                    "timestamp": e.timestamp.strftime("%Y-%m-%d %H:%M:%S.%f"),
                    "distinct_id": e.distinct_id,
                    "person_id": e.person_id,
                    "properties": json.dumps({**e.properties, **(exception if e.event == "$exception" else {})}),
                }
            )
            for index, e in enumerate(world.events)
            if e.timestamp < self.now
        )
        self.session.query(f"INSERT INTO events FORMAT JSONEachRow\n{rows}")
        self._define(events)
        self._describe()
        self._seed(world)
        # The session stays writable for the scratchpad tools. A scout's query cannot write: `to_clickhouse`
        # accepts one SELECT and refuses the table functions and output clauses.
        self.session.query(f"SET max_result_rows = {MAX_ROWS + 1}, result_overflow_mode = 'break'")
        self.session.query("SET max_execution_time = 20, max_block_size = 64")

    def _define(self, events) -> None:
        """The two definition tables a scout reads to learn what the project tracks."""
        first_seen: dict[str, datetime] = {}
        last_seen: dict[str, datetime] = {}
        property_types: dict[str, str] = {}
        for e in events:
            first_seen[e.event] = min(first_seen.get(e.event, e.timestamp), e.timestamp)
            last_seen[e.event] = max(last_seen.get(e.event, e.timestamp), e.timestamp)
            for key in e.properties:
                property_types[key] = "Numeric" if key in self.numeric else "String"
        stamp = "%Y-%m-%d %H:%M:%S.%f"
        definitions = "\n".join(
            json.dumps(
                {
                    "id": str(uuid5(NAMESPACE_URL, f"event-definition:{name}")),
                    "name": name,
                    "created_at": first_seen[name].strftime(stamp),
                    "last_seen_at": last_seen[name].strftime(stamp),
                }
            )
            for name in sorted(first_seen)
        )
        properties = "\n".join(
            json.dumps(
                {
                    "id": str(uuid5(NAMESPACE_URL, f"property-definition:{name}")),
                    "name": name,
                    "type": "event",
                    "property_type": property_type,
                    "is_numerical": property_type == "Numeric",
                }
            )
            for name, property_type in sorted(property_types.items())
        )
        self.session.query(f"INSERT INTO {SYSTEM_DATABASE}.event_definitions FORMAT JSONEachRow\n{definitions}")
        self.session.query(f"INSERT INTO {SYSTEM_DATABASE}.property_definitions FORMAT JSONEachRow\n{properties}")

    def _insert(self, table: str, rows: list[dict[str, object]]) -> None:
        if rows:
            lines = "\n".join(json.dumps(row) for row in rows)
            self.session.query(f"INSERT INTO {_engine_name(table)} FORMAT JSONEachRow\n{lines}")

    def _seed_objects(self, world: synthesizer.SynthWorld) -> None:
        """The planted rows of `system.*` tables, and the error tracking issue of a planted exception."""
        planted: dict[str, list[dict[str, object]]] = {}
        for row in world.system_rows:
            if row.at < self.now:
                # A nested value is a JSON column, which the engine holds as text.
                values = {k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in row.values.items()}
                planted.setdefault(row.table, []).append(values)
        for table, rows in planted.items():
            self._insert(table, rows)
        if world.exception is not None:
            issue_id = seeded_id(self.world_name, "issue")
            seen = min(e.timestamp for e in world.events if e.event == "$exception").strftime(_STAMP)
            self._insert(
                "system.error_tracking_issues",
                [
                    {
                        "id": issue_id,
                        "created_at": seen,
                        "status": "active",
                        "name": world.exception.issue_name,
                        "description": world.exception.value,
                    }
                ],
            )
            self._insert(
                "system.error_tracking_issue_fingerprints",
                [
                    {
                        "id": seeded_id(self.world_name, "fingerprint"),
                        "issue_id": issue_id,
                        "fingerprint": world.exception.fingerprint,
                        "first_seen": seen,
                    }
                ],
            )

    def _seed(self, world: synthesizer.SynthWorld) -> None:
        """What the project already holds besides events: the scout's config, its earlier runs and their
        reports, its scratchpad, and the error tracking issue.

        A world with an empty inbox and an empty scratchpad is a first run, so it has no run history.
        """
        name, spec = self.world_name, world.spec
        config_id = seeded_id(name, "config")
        first_seen = self.anchor - timedelta(days=spec.history_days)
        runs: list[dict[str, object]] = []

        def run(kind: str, at: datetime, summary: str, report_ids: list[str]) -> str:
            run_id = seeded_id(name, f"run:{kind}")
            runs.append(
                {
                    "id": run_id,
                    "scout_config_id": config_id,
                    "skill_name": SCOUT_SKILL,
                    "skill_version": 1,
                    "summary": summary,
                    "emitted_count": len(report_ids),
                    "emitted_finding_ids": json.dumps([f"{kind}-finding"] if report_ids else []),
                    "emitted_report_ids": json.dumps(report_ids),
                    "edited_report_ids": "[]",
                    "created_at": at.strftime(_STAMP),
                    "updated_at": at.strftime(_STAMP),
                }
            )
            return run_id

        coverage_run = None
        if world.reports or world.scratchpad or self.prior:
            coverage_run = run(
                "coverage",
                first_seen + timedelta(days=1, hours=6),
                "First coverage pass: mapped the live data, nothing cleared the report bar.",
                [],
            )
        reports, emissions = [], []
        report_runs: dict[str, str] = {}
        for report in world.reports:
            kind = "covering" if report.covers_finding else "unrelated"
            report_id = seeded_id(name, f"report:{kind}")
            at = self.anchor - timedelta(days=report.created_days_ago) + timedelta(hours=6)
            report_runs[kind] = run(kind, at, f"Filed one report: {report.title}.", [report_id])
            reports.append(
                {
                    "id": report_id,
                    "title": report.title,
                    "summary": report.summary,
                    "status": "ready",
                    "actionability": "requires_human_input",
                    "signal_count": 1,
                    "total_weight": 1.0,
                    "created_at": at.strftime(_STAMP),
                    "updated_at": at.strftime(_STAMP),
                    "first_visible_at": at.strftime(_STAMP),
                    "last_run_at": at.strftime(_STAMP),
                }
            )
            emissions.append(
                {
                    "id": seeded_id(name, f"emission:{kind}"),
                    "run_id": report_runs[kind],
                    "finding_id": f"{kind}-finding",
                    "description": report.title,
                    "severity": "medium",
                    "tags": "[]",
                    "emitted_at": at.strftime(_STAMP),
                }
            )
        onset = self.anchor - timedelta(days=spec.onset_days_ago)
        memory = []
        for entry in world.scratchpad:
            prefix = entry.key.split(":")[0]
            if prefix == "report":
                # Written by the run that filed the report it points at.
                run_id = report_runs.get("covering", coverage_run)
            elif prefix == "watch":
                run_id = run(
                    "watch",
                    onset + timedelta(days=1, hours=6),
                    "One odd day for one segment. Saved a watch note, filed nothing.",
                    [],
                )
            elif prefix == "noise":
                run_id = run(
                    "noise",
                    onset + timedelta(days=2, hours=6),
                    "The team said the change is expected. Saved a note, filed nothing.",
                    [],
                )
            else:
                run_id = coverage_run
            noted_at = next(r["created_at"] for r in runs if r["id"] == run_id)
            memory.append(
                {
                    "id": seeded_id(name, f"scratchpad:{entry.key}"),
                    "key": entry.key,
                    "content": entry.content.format(report_id=seeded_id(name, "report:covering")),
                    "created_at": noted_at,
                    "updated_at": noted_at,
                    "created_by_run_id": run_id,
                    "created_by_identity": SCOUT_SKILL,
                }
            )
        # Rows dated after this run's day do not exist yet.
        cutoff = self.now.strftime(_STAMP)
        runs = [r for r in runs if str(r["created_at"]) < cutoff]
        reports = [r for r in reports if str(r["created_at"]) < cutoff]
        live_runs = {r["id"] for r in runs}
        emissions = [e for e in emissions if e["run_id"] in live_runs]
        memory = [m for m in memory if m["created_by_run_id"] in live_runs]
        if self.prior:
            prior_at = str(self.prior["at"])
            previous = seeded_id(name, "run:previous")
            filed = [str(r["id"]) for r in self.prior["reports"]]
            runs.append(
                {
                    "id": previous,
                    "scout_config_id": config_id,
                    "skill_name": SCOUT_SKILL,
                    "skill_version": 1,
                    "summary": str(self.prior.get("summary") or "")[:1000],
                    "emitted_count": len(filed),
                    "emitted_finding_ids": json.dumps([f"previous-finding-{i}" for i in range(len(filed))]),
                    "emitted_report_ids": json.dumps(filed),
                    "edited_report_ids": json.dumps(sorted({e["report_id"] for e in self.prior["edits"]})),
                    "created_at": prior_at,
                    "updated_at": prior_at,
                }
            )
            reports.extend(self._report_row(r, prior_at) for r in self.prior["reports"])
            emissions.extend(
                {
                    "id": seeded_id(name, f"emission:previous:{i}"),
                    "run_id": previous,
                    "finding_id": f"previous-finding-{i}",
                    "description": r["title"],
                    "severity": "medium",
                    "tags": "[]",
                    "emitted_at": prior_at,
                }
                for i, r in enumerate(self.prior["reports"])
            )
            if self.prior.get("memory") is not None:
                memory = [dict(m) for m in self.prior["memory"]]
        self._insert(
            "system.scout_configs",
            [
                {
                    "id": config_id,
                    "skill_name": SCOUT_SKILL,
                    "display_name": "General scout",
                    "status": "active",
                    "managed_by": "posthog",
                    "run_interval_minutes": 1440,
                    "last_run_at": max((str(r["created_at"]) for r in runs), default=None),
                    "consecutive_failure_count": 0,
                    "created_at": first_seen.strftime(_STAMP),
                    "updated_at": first_seen.strftime(_STAMP),
                }
            ],
        )
        self._insert("system.scout_runs", runs)
        self._insert("system.scout_run_emissions", emissions)
        self.report_ids = {str(report["id"]) for report in reports}
        self._insert("system.inbox_reports", reports)
        self.memory: dict[str, dict[str, object]] = {str(row["key"]): row for row in memory}
        self._insert("system.scout_scratchpad", memory)
        self._seed_objects(world)

    @staticmethod
    def _report_row(report: dict[str, str], at: str) -> dict[str, object]:
        return {
            "id": report["id"],
            "title": report["title"],
            "summary": report["summary"],
            "status": "ready",
            "actionability": "requires_human_input",
            "signal_count": 1,
            "total_weight": 1.0,
            "created_at": at,
            "updated_at": at,
            "first_visible_at": at,
            "last_run_at": at,
        }

    def file(self, report: dict[str, str]) -> None:
        """Put a report this run filed into the inbox, so a later query and `scout-edit-report` can see it."""
        self.report_ids.add(report["id"])
        self._insert("system.inbox_reports", [self._report_row(report, self.now.strftime(_STAMP))])

    def _store_memory(self) -> None:
        # The engine's in-memory tables take no row deletes, so a write replaces the table's rows.
        self.session.query(f"TRUNCATE TABLE {_engine_name('system.scout_scratchpad')}")
        self._insert("system.scout_scratchpad", list(self.memory.values()))

    def remember(self, key: str, content: str) -> str:
        """Upsert a scratchpad entry, as production does on `(team, key)`."""
        now = self.now.strftime(_STAMP)
        existing = self.memory.get(key)
        self.memory[key] = {
            "id": seeded_id(self.world_name, f"scratchpad:{key}"),
            "created_at": now,
            **(existing or {}),
            "key": key,
            "content": content,
            "updated_at": now,
            "created_by_identity": SCOUT_SKILL,
        }
        self._store_memory()
        return "Entry updated." if existing else "Entry saved."

    def forget(self, key: str) -> str:
        if self.memory.pop(key, None) is None:
            return "No entry has that key."
        self._store_memory()
        return "Entry forgotten."

    def has_report(self, report_id: str) -> bool:
        return report_id in self.report_ids

    def _describe(self) -> None:
        """`system.information_schema.tables` and `.columns`, filled from the catalog."""
        self._insert(
            "system.information_schema.tables",
            [
                {
                    "table_catalog": table["name"],
                    "table_schema": _schema(table["name"]),
                    "table_name": table["name"],
                    "table_type": "posthog" if table["name"] == "events" else _schema(table["name"]),
                    "description": table["description"],
                }
                for table in CATALOG
            ],
        )
        self._insert(
            "system.information_schema.columns",
            [
                {
                    "table_schema": _schema(table["name"]),
                    "table_name": table["name"],
                    "column_name": column["name"],
                    "ordinal_position": position,
                    "data_type": column["type"],
                    "is_nullable": column.get("nullable", False),
                    "is_array": column["type"] == "Array",
                    "field_kind": column.get("kind", "column"),
                    "description": column["description"],
                }
                for table in CATALOG
                for position, column in enumerate(table["columns"], start=1)
            ],
        )

    def run(self, query: str) -> str:
        try:
            statement, expressions = to_clickhouse(query, self.now, self.numeric)
        except QueryRejected as rejected:
            return f"SQL error: {rejected}"
        try:
            result = json.loads(self.session.query(statement, "JSONCompact").bytes() or b"{}")
        except Exception as error:
            # The engine quotes the rewritten SQL back; show the query as the scout wrote it.
            message = re.sub(r"\s+", " ", str(error)).split(" Stack trace:")[0]
            message = _column_name(message, expressions)
            message = message.replace(f"{INFORMATION_SCHEMA_DATABASE}.", "system.information_schema.")
            message = message.replace(f"{SYSTEM_DATABASE}.", "system.")
            return f"SQL error: {message[:MAX_ERROR_CHARS]}"
        rows = result.get("data", [])
        header = " | ".join(_column_name(column["name"], expressions) for column in result.get("meta", []))
        lines = [" | ".join(_cell(value) for value in row) for row in rows[:MAX_ROWS]]
        note = f"\n(first {MAX_ROWS} rows only; add a LIMIT or aggregate)" if len(rows) > MAX_ROWS else ""
        return "\n".join([header, *lines]) + note


def _column_name(name: str, expressions: dict[str, str]) -> str:
    """Name an unaliased property column as PostHog does, not by the expression the rewrite generated."""
    if name in expressions:
        return expressions[name]
    for expression, key in expressions.items():
        name = name.replace(expression, f"properties.{key}")
    return name


def _cell(value: object) -> str:
    text = "NULL" if value is None else value if isinstance(value, str) else json.dumps(value)
    return text if len(text) <= MAX_CELL_CHARS else text[:MAX_CELL_CHARS] + "..."


class ScoutToolset(vf.Toolset[vf.ToolsetConfig, ScoutState]):
    TOOL_PREFIX = None

    async def setup_task(self, task) -> None:
        data = getattr(task, "data", task)
        get = data.get if isinstance(data, dict) else lambda key: getattr(data, key)
        self.project = Project(str(get("world")), str(get("anchor")), get("now"), get("prior"))

    @vf.tool(name="execute-sql")
    def execute_sql(self, query: str) -> str:
        """Run one read-only SQL SELECT over the project's data and return the rows.

        The dialect is PostHog SQL (ClickHouse functions). The `events` table has the columns uuid, event,
        timestamp, distinct_id, person_id and properties. Read an event property as `properties.$browser`.
        `system.information_schema.tables` and `.columns` describe every table, among them the `system.*`
        tables that hold the project's own objects.
        At most 100 rows come back, so aggregate.
        """
        self.state.queries += 1
        self.state.read_scratchpad = self.state.read_scratchpad or "scout_scratchpad" in query
        return self.project.run(query)

    @vf.tool(name="scout-emit-report")
    def emit_report(self, title: str, summary: str, subject: str) -> str:
        """File a report to the team's inbox about one real problem.

        `subject` names the one thing the report is about, in a few words. For a segment write the property and
        the value, as in `$browser = Safari`. Otherwise name the event, property, URL parameter, page, flag,
        data source, error type or session.
        """
        run = 2 if self.project.prior else 1
        report = {
            "id": seeded_id(self.project.world_name, f"report:run{run}:{len(self.state.reports)}"),
            "title": title,
            "summary": summary,
            "subject": subject,
        }
        self.project.file(report)
        self.state.reports = [*self.state.reports, report]
        return f"Report filed with id {report['id']}."

    @vf.tool(name="scout-edit-report")
    def edit_report(self, report_id: str, note: str) -> str:
        """Add what this run found to a report that is already in the inbox, in place of filing a duplicate.

        `report_id` is the `id` of a row in `system.inbox_reports`.
        """
        if not self.project.has_report(report_id.strip()):
            return "No report has that id. Read `system.inbox_reports` for the ids."
        self.state.edits = [*self.state.edits, {"report_id": report_id.strip(), "note": note}]
        return "Report updated."

    @vf.tool(name="scout-scratchpad-remember")
    def scratchpad_remember(self, key: str, content: str) -> str:
        """Save a note for your later runs, or replace the note already stored under `key`.

        Read your notes with SQL on `system.scout_scratchpad`. Keys carry a prefix that says what the note is,
        for example `pattern:`, `watch:`, `noise:`, `addressed:` or `report:`.
        """
        self.state.memory_writes = [*self.state.memory_writes, key]
        result = self.project.remember(key.strip()[:300], content)
        self.state.memory = list(self.project.memory.values())
        return result

    @vf.tool(name="scout-scratchpad-forget")
    def scratchpad_forget(self, key: str) -> str:
        """Delete the scratchpad note stored under `key`."""
        self.state.memory_writes = [*self.state.memory_writes, key]
        result = self.project.forget(key.strip())
        self.state.memory = list(self.project.memory.values())
        return result


if __name__ == "__main__":
    ScoutToolset.run()
