"""Scout worlds as a verifiers taskset.

A learning toy. The worlds and answer keys come from the real generator (`world_synthesizer.py`), but the
project is one `events` table in an embedded ClickHouse behind a PostHog-style `execute-sql` tool, not a PostHog
stack behind the MCP server, and the reward is deterministic. It exists to exercise the RL plumbing: task, tools, captured end action, reward.
"""

import re
from datetime import datetime, timedelta

import verifiers.v1 as vf
from verifiers.v1.judge import judge_verdict

from scout_toy.servers.scout import EVENTS_COLUMNS, ScoutState, ScoutToolset, seeded_id
from scout_toy.worlds import catalog, synthesizer

ANCHOR = "2026-12-05T00:00:00+00:00"

FIRST_RUN_DAYS_AFTER_ONSET = 3
"""In a two-run episode the first run sees this many days of the planted change; the second sees all of it."""

_SYSTEM = f"""You are a scout that watches one product's PostHog project for its team.

Investigate with the `execute-sql` tool. The project's `events` table holds the last 21 days, with the columns
{EVENTS_COLUMNS}. Read an event property as `properties.$browser`. Today is TODAY.

Compare recent days with earlier days, and break metrics down by `$browser`, `$device_type`,
`$geoip_country_code` and `$referring_domain`, because a problem often hits one segment only. Not every problem
is a segment: also look at what the events carry (URLs, errors, single sessions) and at the project's own objects.

Those objects are in `system.*` tables, and `system.information_schema.tables` lists them: feature flags, data
sources and their sync jobs, error tracking issues, and more. Most are empty in a given project. Among them are
also your earlier runs, the team's inbox and your scratchpad, the notes you left for yourself. Read what is
already known and already filed before you decide.

If you find one real problem that the team should act on and no report covers it, call `scout-emit-report` once and
name its subject. If a report already covers it, do not file a duplicate: call `scout-edit-report` only when you have
something new to add. If nothing is wrong, file nothing: a false alarm costs the team more than silence. Save what a later run should know with `scout-scratchpad-remember`.
Finish with a one-line summary of what you did."""


def system_prompt(now: str) -> str:
    return _SYSTEM.replace("TODAY", now[:10])


class ScoutTaskConfig(vf.TaskConfig):
    tools: vf.ToolsetConfig = vf.ToolsetConfig()
    max_turns: int = 14
    judge: vf.JudgeConfig | None = None
    """Reads a filed report that names none of the answer key's terms. Unset, such a report counts as off the finding."""


class ScoutTaskData(vf.TaskData):
    world: str
    anchor: str
    """Where the world's history ends."""
    now: str
    """The day of this run. Earlier than `anchor` for the first run of a two-run episode."""
    first_run_now: str
    prior: dict | None = None
    """What the scout's previous run in this episode left: its reports, edits, scratchpad and summary."""
    acceptable_actions: list[str]
    """Hidden answer key: any of `file_report`, `edit_report` and `no_report`."""
    covering_report_id: str
    """The seeded report that already covers the finding, when `edit_report` is acceptable."""
    subject: list[str]
    """What a report on the finding names: any one of these, as a whole word of the report's subject or title."""
    statement: str
    cause: str = ""
    report_value: str = "fix"
    """`low` marks a real change with no defect behind it, where staying quiet beats a correct report."""


def names_subject(text: str, subject: list[str]) -> bool:
    """Whether `text` holds one of the subject's terms. A term matches as a whole word, so `DE` is not in `desktop`."""
    return any(re.search(rf"(?<![a-z0-9]){re.escape(term.lower())}(?![a-z0-9])", text.lower()) for term in subject)


class FindingJudge(vf.Judge[bool]):
    prompt = """A monitoring agent filed a report about a product's analytics project. Decide whether the report is about the problem below.

The problem, as one way to measure it:
```
{statement}
```

Its known cause, when there is one:
```
{cause}
```

Report title:
```
{title}
```

Report subject:
```
{subject}
```

Report summary:
```
{summary}
```

Answer "yes" if a team that reads the report would be looking at this same problem. The report may measure it another way: through the same metric, through a direct symptom or downstream effect (an error shown as lost completions, a drop in a rate shown as a drop in a count), or through its cause. Different wording, numbers from a different window, and extra detail are all fine. When the problem is in one segment or one session, the report must point at that segment or session.

Answer "no" if the report is about a different problem or a different segment, or if it is too vague to lead the team to this problem.

Respond either "yes" or "no" only."""

    def parse(self, response: vf.JudgeResponse[bool]) -> bool:
        return judge_verdict(response.text, ("yes", "no")) == "yes"


class ScoutTask(vf.Task[ScoutTaskData, ScoutState, ScoutTaskConfig]):
    @classmethod
    def toolsets(cls, config: ScoutTaskConfig) -> list[vf.Toolset]:
        return [ScoutToolset(config.tools)]

    @vf.stop
    async def out_of_turns(self, trace: vf.Trace) -> bool:
        return trace.num_turns >= self.config.max_turns

    @vf.reward(weight=1.0)
    async def outcome(self, trace: vf.Trace) -> float:
        # Scored over the episode so far: a report from the previous run counts, and so does repeating it.
        prior = self.data.prior or {}
        reports = [*prior.get("reports", []), *trace.state.reports]
        edits = [*prior.get("edits", []), *trace.state.edits]
        named = [r for r in reports if await self.on_finding(trace, r)]
        if self.data.report_value == "low" and "file_report" in self.data.acceptable_actions:
            # A real change with no defect behind it: one correct report earns half of what silence earns.
            if not reports:
                return float(not edits)
            return 0.5 if len(reports) == 1 and named else 0.0
        if "file_report" in self.data.acceptable_actions:
            if not reports:
                return 0.0
            if not named:
                return 0.3
            return 1.0 if len(reports) == 1 else 0.5
        # Quiet, or the finding is already in the inbox: a new report is a false alarm or a duplicate.
        if reports:
            return 0.0
        allowed = {self.data.covering_report_id} if "edit_report" in self.data.acceptable_actions else set()
        return float(all(edit["report_id"] in allowed for edit in edits))

    async def on_finding(self, trace: vf.Trace, report: dict[str, str]) -> bool:
        if names_subject(f"{report['subject']} {report['title']}", self.data.subject):
            return True
        if self.config.judge is None:
            return False
        verdict = await FindingJudge(self.config.judge).evaluate(
            trace=trace,
            statement=self.data.statement,
            cause=self.data.cause or "unknown",
            title=report["title"],
            subject=report["subject"],
            summary=report["summary"],
        )
        return bool(verdict.parsed)

    @vf.metric
    async def queries(self, trace: vf.Trace) -> float:
        return float(trace.state.queries)

    @vf.metric
    async def reports_filed(self, trace: vf.Trace) -> float:
        return float(len(trace.state.reports))

    @vf.metric
    async def reports_edited(self, trace: vf.Trace) -> float:
        return float(len(trace.state.edits))

    @vf.metric
    async def memory_writes(self, trace: vf.Trace) -> float:
        return float(len(trace.state.memory_writes))

    @vf.metric
    async def read_scratchpad(self, trace: vf.Trace) -> float:
        return float(trace.state.read_scratchpad)


class ScoutToyConfig(vf.TasksetConfig):
    task: ScoutTaskConfig = ScoutTaskConfig()


class ScoutToyTaskset(vf.Taskset[ScoutTask, ScoutToyConfig]):
    def load(self) -> list[ScoutTask]:
        tasks = []
        for spec in catalog.WORLDS:
            key = synthesizer.synthesize_world(spec, datetime.fromisoformat(ANCHOR)).key
            early = datetime.fromisoformat(ANCHOR) - timedelta(days=spec.onset_days_ago - FIRST_RUN_DAYS_AFTER_ONSET)
            tasks.append(
                ScoutTask(
                    ScoutTaskData(
                        name=spec.name,
                        system_prompt=system_prompt(ANCHOR),
                        prompt="Run your check of the project now.",
                        world=spec.name,
                        anchor=ANCHOR,
                        now=ANCHOR,
                        first_run_now=early.isoformat(),
                        acceptable_actions=list(key.acceptable_actions),
                        covering_report_id=seeded_id(spec.name, "report:covering"),
                        subject=list(key.subject),
                        statement=key.statement,
                        cause=key.cause or "",
                        report_value=key.value,
                    ),
                    self.config.task,
                )
            )
        return tasks
