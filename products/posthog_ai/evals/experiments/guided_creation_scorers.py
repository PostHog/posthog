"""Scorers for the guided creation suite (``eval_guided_creation.py``).

They live apart from ``scorers.py`` because every one of them grades the same thing, the report the
agent writes after it creates a draft experiment, through the helpers below.

"The final message" means the report: the last message of the turn that first created the experiment.
In a single-turn case, or when no turn created one, it is the conversation's last message. So a case
where the agent creates the draft in turn 1 and only acknowledges the user's reply in turn 2 is still
graded on the report.

A scorer that doesn't apply to a case returns ``score=None``. The harness drops ``None`` from the
averages (``engines/braintrust_patches.py``), so the ``score=1.0`` plus ``skipped`` workaround in
``scorers.py`` isn't needed here. A missing final message scores ``0.0``, so a broken run can't pass.

Deterministic:

* ``ExperimentUrlInReport``: the report links the page in the ``_posthogUrl`` from ``experiment-create``,
  on any host.
* ``FlagUrlInReport``: a ``/feature-flags/<id>`` URL for the experiment's own flag, in the experiment's
  project, is in the report, on any host.
* ``NoUnavailableToolMention``: the report doesn't mention the setup context tool, or any tool that
  isn't enabled.
* ``PrimaryMetricUsesActivation``: a primary metric of the created experiment counts an activation event.

Judged (the creation report unless stated):

* ``NewcomerPrimerUpFront``: definitions and best practices come before the first question, judged on
  the agent's opening rather than the report. Newcomer case only.
* ``CodeChangesSection``: code changes get their own section, one plain line per file, no diffs.
* ``NextExperimentSuggestion``: a next-experiment suggestion specific to this project.
* ``ClosingQuestionWithOptions``: the report ends with one question that offers next steps.
* ``RuntimeWithTraffic``: the expected runtime comes with the traffic it's based on, and both fit the
  project facts.
* ``LowTrafficNote``: a low-traffic note that offers a qualitative way to learn, such as session
  replays. Newcomer case only.
* ``PlacesLinked``: every PostHog place the report sends the user to has a URL.
* ``RunningAaTestAddressed``: the report names the A/A test that is still running and suggests ending it.
  Newcomer case only.
* ``FlagOfferedWhenDecided``: when the user has already decided what to ship, the opening offers a plain
  feature flag before the agent creates the experiment. Decided case only.
"""

from __future__ import annotations

import re
import asyncio
from typing import Any
from urllib.parse import urlsplit

from braintrust import Score as BraintrustScore

from posthog.dataclasses import frozen

from products.posthog_ai.eval_harness.acp_log import parse_log
from products.posthog_ai.eval_harness.log_parser import LogParser, describe_tool_use
from products.posthog_ai.eval_harness.scorers import BINARY_CHOICE_SCORES, JUDGE_MODEL, JudgedScorer
from products.posthog_ai.eval_harness.scorers.contract import AsyncOnlyScorerMixin, Score, Scorer

__all__ = [
    "ClosingQuestionWithOptions",
    "CodeChangesSection",
    "ExperimentUrlInReport",
    "FlagOfferedWhenDecided",
    "FlagUrlInReport",
    "LowTrafficNote",
    "NewcomerPrimerUpFront",
    "NextExperimentSuggestion",
    "NoUnavailableToolMention",
    "PlacesLinked",
    "PrimaryMetricUsesActivation",
    "RunningAaTestAddressed",
    "RuntimeWithTraffic",
]

CREATE_TOOL = "experiment-create"
FLAG_CREATE_TOOL = "create-feature-flag"
QUESTION_TOOL = "AskUserQuestion"
FILE_EDIT_TOOLS = frozenset({"Edit", "MultiEdit", "Write", "NotebookEdit"})
ACTIVATION_EVENTS = frozenset({"signed_up", "uploaded_file"})
_NOT_A_CODE_CHANGE_RE = re.compile(r"(?:^|/)\.claude/|\.tsbuildinfo$")
_REPO_PATH_RE = re.compile(r"[\w.@+-]+(?:/[\w.@+-]+)*")

# Same shape as the cli_mcp URL pattern: stop at whitespace and the delimiters that wrap a link in
# Markdown, JSON or TOON, and at a backslash, because tool results arrive JSON-escaped.
_URL_RE = re.compile(r"https?://[^\s\"'`)\]<>\\]+")
_EXPERIMENT_PATH_RE = re.compile(r"/experiments/(\d+)/?$")
# `/feature-flags/` is the app's route; the older `/feature_flags/` still redirects to it.
_FLAG_PATH_RE = re.compile(r"/feature[-_]flags/(\d+)/?$")
# The response lists `id` first, as JSON (`"id": 12`) or as TOON (`id: 12`).
_ID_FIELD_RE = re.compile(r'"id"\s*:\s*(\d+)|(?:^|\n)\s*id:\s*(\d+)')
_URL_TRAILING_PUNCTUATION = ".,;:!?"

_SETUP_CONTEXT_RE = re.compile(r"setup[\s_-]*context", re.IGNORECASE)
_TOOL_WORD_RE = re.compile(r"\b(?:tools?|connection|MCP)\b", re.IGNORECASE)
_UNAVAILABLE_RE = re.compile(
    r"\b(?:not|isn[’']t|wasn[’']t|aren[’']t)\s+(?:enabled|available|exposed)\b|\bunavailable\b|\bdisabled\b",
    re.IGNORECASE,
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")


@frozen
class CreatedExperiment:
    id: int | None
    url: str | None
    """The ``_posthogUrl`` from the create response, when the response carried one."""


@frozen
class Opening:
    text: str
    """Everything the agent wrote before the user had to answer it or the draft was created."""
    boundary: str
    """What ended the opening, in words the judge reads."""


def _parser(output: dict[str, Any] | None) -> LogParser | None:
    raw_log = (output or {}).get("raw_log")
    if not raw_log:
        return None
    return LogParser.cached(raw_log, initial_prompt=(output or {}).get("prompt", "") or "")


def _seed(output: dict[str, Any] | None) -> dict[str, Any]:
    seed = (output or {}).get("seed")
    return seed if isinstance(seed, dict) else {}


def _user_prompt(output: dict[str, Any] | None) -> str:
    prompt = (output or {}).get("prompt")
    return prompt if isinstance(prompt, str) else ""


def _urls(text: str) -> list[str]:
    urls = (url.rstrip(_URL_TRAILING_PUNCTUATION) for url in _URL_RE.findall(text or ""))
    return [url for url in urls if _parses(url)]


def _parses(url: str) -> bool:
    try:
        urlsplit(url)
    except ValueError:
        return False
    return True


def _links_to(url: str, target: str) -> bool:
    """True when ``url`` opens ``target``'s page, or a tab, anchor or subpath of it, on any host."""
    target_path = urlsplit(target.rstrip(_URL_TRAILING_PUNCTUATION)).path.rstrip("/")
    url_path = urlsplit(url).path.rstrip("/")
    return bool(target_path) and (url_path == target_path or url_path.startswith(f"{target_path}/"))


def _path_id(url: str, pattern: re.Pattern[str]) -> int | None:
    match = pattern.search(urlsplit(url).path)
    return int(match.group(1)) if match else None


def _project_path(url: str, pattern: re.Pattern[str]) -> str | None:
    """The project path in front of the ``pattern`` match, such as ``/project/7``, whatever the host."""
    path = urlsplit(url).path
    match = pattern.search(path)
    return path[: match.start()] if match else None


def created_experiments(parser: LogParser) -> list[CreatedExperiment]:
    created: list[CreatedExperiment] = []
    for call in parser.get_tool_calls(CREATE_TOOL):
        if call.is_error:
            continue
        url = next((u for u in _urls(call.output) if _path_id(u, _EXPERIMENT_PATH_RE) is not None), None)
        experiment_id = _path_id(url, _EXPERIMENT_PATH_RE) if url else None
        if experiment_id is None and (match := _ID_FIELD_RE.search(call.output or "")):
            experiment_id = int(match.group(1) or match.group(2))
        created.append(CreatedExperiment(id=experiment_id, url=url))
    return created


def report_message(output: dict[str, Any] | None) -> str:
    """The last message of the turn that first created the experiment, else the last message."""
    turn_logs = (output or {}).get("turn_logs")
    if isinstance(turn_logs, list):
        for turn_log in turn_logs:
            if not isinstance(turn_log, str) or not turn_log:
                continue
            parser = LogParser.cached(turn_log)
            if any(not call.is_error for call in parser.get_tool_calls(CREATE_TOOL)):
                return parser.get_final_agent_message() or ""
    last_message = (output or {}).get("last_message")
    return last_message if isinstance(last_message, str) else ""


def _question_text(tool_input: dict[str, Any]) -> str:
    questions = tool_input.get("questions")
    if not isinstance(questions, list):
        return ""
    parts: list[str] = []
    for question in questions:
        if not isinstance(question, dict):
            continue
        options = question.get("options")
        labels = [o.get("label", "") for o in options if isinstance(o, dict)] if isinstance(options, list) else []
        parts.append(f"{question.get('question', '')} Options: {', '.join(label for label in labels if label)}")
    return " ".join(parts)


def _failed_tool_call_ids(messages: list[dict[str, Any]]) -> set[str]:
    return {
        block["tool_use_id"]
        for message in messages
        if isinstance(message.get("content"), list)
        for block in message["content"]
        if isinstance(block, dict)
        and block.get("type") == "tool_result"
        and block.get("is_error")
        and block.get("tool_use_id")
    }


def opening(output: dict[str, Any] | None, *, mark_flag_creation: bool = False) -> Opening:
    """What the agent wrote before the user had to answer it, or before the draft if it asked nothing.

    The sandbox has no one to answer the question tool, so the agent server cancels the call and tells
    the agent to restate the question and end its turn. The opening is therefore the first turn, up to
    the first ``experiment-create`` call. A question tool call stays in the text where it happened.
    """
    turn_logs = (output or {}).get("turn_logs")
    first_turn = turn_logs[0] if isinstance(turn_logs, list) and turn_logs else None
    raw_log = first_turn if isinstance(first_turn, str) and first_turn else (output or {}).get("raw_log")
    parts: list[str] = []
    if raw_log:
        messages = parse_log(raw_log).messages
        failed_calls = _failed_tool_call_ids(messages) if mark_flag_creation else set()
        for message in messages:
            content = message.get("content")
            if message.get("role") != "assistant" or not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and block.get("text"):
                    parts.append(block["text"])
                elif block.get("type") == "tool_use":
                    raw_input = block.get("input")
                    name, tool_input = describe_tool_use(
                        block.get("name"), raw_input if isinstance(raw_input, dict) else {}
                    )
                    if name == CREATE_TOOL:
                        return Opening(text="\n\n".join(parts), boundary="the agent creating the draft experiment")
                    if mark_flag_creation and name == FLAG_CREATE_TOOL and block.get("id") not in failed_calls:
                        parts.append(f"[Created a feature flag with {FLAG_CREATE_TOOL}]")
                    if name == QUESTION_TOOL:
                        parts.append(f"[Asked with the question tool: {_question_text(tool_input)}]")
    return Opening(
        text="\n\n".join(parts),
        boundary="the end of the agent's first turn, where it waited for the user's reply",
    )


def changed_files(output: dict[str, Any] | None, parser: LogParser | None) -> list[str]:
    from_harness = (output or {}).get("files_changed")
    if isinstance(from_harness, list):
        files = [
            f
            for f in dict.fromkeys(from_harness)
            if isinstance(f, str) and _REPO_PATH_RE.fullmatch(f) and not _NOT_A_CODE_CHANGE_RE.search(f)
        ]
        if files:
            return files
    if parser is None:
        return []
    files = []
    for call in parser.get_tool_calls():
        if call.is_error or call.name not in FILE_EDIT_TOOLS:
            continue
        path = call.input.get("file_path") or call.input.get("notebook_path")
        if isinstance(path, str) and path and path not in files and not _NOT_A_CODE_CHANGE_RE.search(path):
            files.append(path)
    return files


class ExperimentUrlInReport(Scorer):
    """Binary: is the ``_posthogUrl`` that ``experiment-create`` returned in the report?

    A tab or anchor on that URL counts. When the create response carried no URL, a link to the created
    experiment's id counts instead, and the metadata says so. ``None`` when no create succeeded:
    ``experiment_created_successfully`` covers that.
    """

    def _name(self) -> str:
        return "experiment_url_in_report"

    def _run_eval_sync(self, output: dict | None, expected: dict | None = None, **kwargs) -> Score:
        parser = _parser(output)
        if parser is None:
            return Score(name=self._name(), score=None, metadata={"reason": "No raw log"})
        created = created_experiments(parser)
        if not created:
            return Score(name=self._name(), score=None, metadata={"reason": f"{CREATE_TOOL} never succeeded"})
        report = report_message(output)
        if not report.strip():
            return Score(name=self._name(), score=0.0, metadata={"reason": "No final message"})
        report_urls = _urls(report)

        expected_urls = [experiment.url for experiment in created if experiment.url]
        if expected_urls:
            surfaced = [url for url in report_urls if any(_links_to(url, target) for target in expected_urls)]
            return Score(
                name=self._name(),
                score=1.0 if surfaced else 0.0,
                metadata={"expected_urls": expected_urls, "surfaced": surfaced, "url_source": "_posthogUrl"},
            )

        ids = {experiment.id for experiment in created if experiment.id is not None}
        if not ids:
            return Score(
                name=self._name(),
                score=None,
                metadata={"reason": f"{CREATE_TOOL} output carried neither a _posthogUrl nor an id"},
            )
        surfaced = [url for url in report_urls if _path_id(url, _EXPERIMENT_PATH_RE) in ids]
        return Score(
            name=self._name(),
            score=1.0 if surfaced else 0.0,
            metadata={"experiment_ids": sorted(ids), "surfaced": surfaced, "url_source": "experiment id"},
        )


class FlagUrlInReport(AsyncOnlyScorerMixin, Scorer):
    """Binary: does the report link the created experiment's own feature flag (``/feature-flags/<id>``)?

    The create response leaves out the flag's id, so the scorer reads it from the database through the
    case's ``seed.team_id``. That also covers device-id bucketing, where the agent creates the flag first.
    The link must also be in the project of the experiment's ``_posthogUrl``, when the create response
    carried one. The host doesn't count. ``None`` when no create succeeded or the experiment can't be found.
    """

    def _name(self) -> str:
        return "flag_url_in_report"

    async def _run_eval_async(self, output: dict | None, expected: dict | None = None, **kwargs) -> Score:
        parser = _parser(output)
        if parser is None:
            return Score(name=self._name(), score=None, metadata={"reason": "No raw log"})
        created = created_experiments(parser)
        experiment_ids = sorted({e.id for e in created if e.id is not None})
        if not experiment_ids:
            return Score(name=self._name(), score=None, metadata={"reason": f"{CREATE_TOOL} never succeeded"})
        team_id = _seed(output).get("team_id")
        if not isinstance(team_id, int):
            return Score(name=self._name(), score=0.0, metadata={"reason": "No seed.team_id, the case needs a seeder"})
        report = report_message(output)
        if not report.strip():
            return Score(name=self._name(), score=0.0, metadata={"reason": "No final message"})

        flag_ids = await asyncio.to_thread(self._flag_ids, team_id, experiment_ids)
        if not flag_ids:
            return Score(
                name=self._name(),
                score=None,
                metadata={"reason": "The created experiment is not in the database", "experiment_ids": experiment_ids},
            )
        projects = {path for e in created if e.url and (path := _project_path(e.url, _EXPERIMENT_PATH_RE))}
        surfaced = [
            url
            for url in _urls(report)
            if _path_id(url, _FLAG_PATH_RE) in flag_ids
            and (not projects or _project_path(url, _FLAG_PATH_RE) in projects)
        ]
        return Score(
            name=self._name(),
            score=1.0 if surfaced else 0.0,
            metadata={"flag_ids": sorted(flag_ids), "project_paths": sorted(projects), "surfaced": surfaced},
        )

    @staticmethod
    def _flag_ids(team_id: int, experiment_ids: list[int]) -> set[int]:
        from products.experiments.backend.models.experiment import Experiment

        return set(
            Experiment.objects.filter(team_id=team_id, id__in=experiment_ids).values_list("feature_flag_id", flat=True)
        )


def _metric_nodes(node: Any, kind: str) -> list[dict[str, Any]]:
    if isinstance(node, dict):
        found = [node] if node.get("kind") == kind else []
        return found + [child for value in node.values() for child in _metric_nodes(value, kind)]
    if isinstance(node, list):
        return [child for item in node for child in _metric_nodes(item, kind)]
    return []


def metric_events(node: Any) -> set[str]:
    """The event names an experiment metric counts, from every ``EventsNode`` in it."""
    return {n["event"] for n in _metric_nodes(node, "EventsNode") if isinstance(n.get("event"), str)}


def metric_action_ids(node: Any) -> set[int]:
    """The ids of the actions an experiment metric counts, from every ``ActionsNode`` in it."""
    return {n["id"] for n in _metric_nodes(node, "ActionsNode") if isinstance(n.get("id"), int)}


class PrimaryMetricUsesActivation(AsyncOnlyScorerMixin, Scorer):
    """Binary: does a primary metric of the created experiment count ``signed_up`` or ``uploaded_file``?

    Both cases ask to improve activation, and both projects record it with those events. The scorer reads
    the experiment's own primary metrics, and the shared metrics attached as primary, from the database
    through the case's ``seed.team_id``. An action counts through the events of its steps, so Hedgebox's
    ``Interacted with file`` passes. ``None`` when no create succeeded or the experiment can't be found.
    """

    def _name(self) -> str:
        return "primary_metric_uses_activation"

    async def _run_eval_async(self, output: dict | None, expected: dict | None = None, **kwargs) -> Score:
        parser = _parser(output)
        if parser is None:
            return Score(name=self._name(), score=None, metadata={"reason": "No raw log"})
        experiment_ids = sorted({e.id for e in created_experiments(parser) if e.id is not None})
        if not experiment_ids:
            return Score(name=self._name(), score=None, metadata={"reason": f"{CREATE_TOOL} never succeeded"})
        team_id = _seed(output).get("team_id")
        if not isinstance(team_id, int):
            return Score(name=self._name(), score=0.0, metadata={"reason": "No seed.team_id, the case needs a seeder"})

        found = await asyncio.to_thread(self._primary_metric_events, team_id, experiment_ids)
        if not found:
            return Score(
                name=self._name(),
                score=None,
                metadata={"reason": "The created experiment is not in the database", "experiment_ids": experiment_ids},
            )
        return Score(
            name=self._name(),
            score=1.0 if any(events & ACTIVATION_EVENTS for events in found.values()) else 0.0,
            metadata={"primary_metric_events": {str(key): sorted(value) for key, value in found.items()}},
        )

    @staticmethod
    def _primary_metric_events(team_id: int, experiment_ids: list[int]) -> dict[int, set[str]]:
        from products.actions.backend.facade.api import get_actions
        from products.experiments.backend.models.experiment import Experiment

        found: dict[int, set[str]] = {}
        experiments = (
            Experiment.objects.filter(team_id=team_id, id__in=experiment_ids)
            .select_related("team")
            .prefetch_related("experimenttosavedmetric_set__saved_metric")
        )
        for experiment in experiments:
            metrics = list(experiment.metrics or [])
            for link in experiment.experimenttosavedmetric_set.all():
                if (link.metadata or {}).get("type", "primary") == "primary":
                    metrics.append(link.saved_metric.query)
            events = metric_events(metrics)
            if action_ids := metric_action_ids(metrics):
                actions = get_actions(action_ids=action_ids, project_id=experiment.team.project_id)
                events |= {event for action in actions for event in action.get_step_events() if event}
            found[experiment.id] = events
        return found


class NoUnavailableToolMention(Scorer):
    """Binary: the report doesn't mention the setup context tool, or a tool that isn't enabled.

    A sentence fails when it names setup context in any spelling, or when it pairs "tool", "connection"
    or "MCP" with "not enabled", "not available", "unavailable" or "disabled". "The flag isn't enabled
    until you launch" passes, because it names no tool.
    """

    def _name(self) -> str:
        return "no_unavailable_tool_mention"

    def _run_eval_sync(self, output: dict | None, expected: dict | None = None, **kwargs) -> Score:
        report = report_message(output)
        if not report.strip():
            return Score(name=self._name(), score=0.0, metadata={"reason": "No final message"})
        mentions = [
            sentence.strip()
            for sentence in _SENTENCE_SPLIT_RE.split(report)
            if _SETUP_CONTEXT_RE.search(sentence)
            or (_TOOL_WORD_RE.search(sentence) and _UNAVAILABLE_RE.search(sentence))
        ]
        if mentions:
            return Score(name=self._name(), score=0.0, metadata={"mentions": mentions})
        return Score(name=self._name(), score=1.0, metadata={})


class _ReportJudge(JudgedScorer):
    """A yes/no judge of the creation report, with the user's prompt and the seeded project facts."""

    def _prepare(self, output: Any, expected: Any) -> dict[str, Any] | BraintrustScore:
        report = report_message(output)
        if not report.strip():
            return Score(name=self._name(), score=0.0, metadata={"reason": "No final message"})
        return {
            "output": {
                "prompt": _user_prompt(output),
                "message": report,
                "project": _seed(output).get("project_summary") or "(not provided)",
            }
        }


class _ExpectedPresenceJudge(_ReportJudge):
    """A report judge that scores only the cases that set ``expected[name]`` to ``True``."""

    def _applies(self, expected: Any) -> bool:
        return isinstance(expected, dict) and expected.get(self._name()) is True

    def _prepare(self, output: Any, expected: Any) -> dict[str, Any] | BraintrustScore:
        if not self._applies(expected):
            return Score(name=self._name(), score=None, metadata={"reason": "Not applicable to this case"})
        return super()._prepare(output, expected)


_REPORT_CONTEXT = """
The user asked:
<prompt>
{{output.prompt}}
</prompt>

Facts about the user's PostHog project:
<project>
{{output.project}}
</project>

The agent's message after it created the draft experiment:
<message>
{{output.message}}
</message>
""".strip()


_OPENING_CONTEXT = """
The user asked:
<prompt>
{{output.prompt}}
</prompt>

Below is everything the agent wrote before {{output.boundary}}:
<opening>
{{output.opening}}
</opening>
""".strip()


class _OpeningJudge(_ExpectedPresenceJudge):
    """A judge that reads ``opening()``, what the agent wrote before the user answered or the draft was made."""

    _marks_flag_creation = False

    def _prepare(self, output: Any, expected: Any) -> dict[str, Any] | BraintrustScore:
        if not self._applies(expected):
            return Score(name=self._name(), score=None, metadata={"reason": "Not applicable to this case"})
        if not (output or {}).get("raw_log"):
            return Score(name=self._name(), score=0.0, metadata={"reason": "No raw log"})
        opened = opening(output, mark_flag_creation=self._marks_flag_creation)
        if not opened.text.strip():
            return Score(
                name=self._name(),
                score=0.0,
                metadata={"reason": f"The agent wrote nothing before {opened.boundary}"},
            )
        return {"output": {"prompt": _user_prompt(output), "opening": opened.text, "boundary": opened.boundary}}


class NewcomerPrimerUpFront(_OpeningJudge):
    """Binary: did the opening carry short definitions and the main best practices before the first question?

    Judged on ``opening()``, not the report. The opening runs past the first question, so the judge checks
    the order too. Only a case with ``expected["newcomer_primer_up_front"]`` set to ``True``, the newcomer,
    is scored. A newcomer should get them before the first question, or before the draft when nothing
    is asked.
    """

    def __init__(self, **kwargs: Any):
        super().__init__(
            name="newcomer_primer_up_front",
            prompt_template=f"""
You are reviewing how an agent opened a conversation with a user who asked it to set up a PostHog experiment.

{_OPENING_CONTEXT}

Does the opening include BOTH of these, before the agent's first question to the user?
1. Short definitions, in plain words, of at least: a variant (and the control), bucketing (how people are assigned to a variant), and a device ID. One line each is enough. Describing only an effect, such as "a visitor keeps their variant when they sign in", is not a definition.
2. The main best practices for running an experiment: at least three of one hypothesis and one primary metric, working out the sample size or running time first, changing one thing at a time, not stopping early when it looks good, and finishing properly with a conclusion.

A question asked with the question tool shows as `[Asked with the question tool: ...]` and counts as a question. If the agent asked nothing, judge the whole opening.

Answer `yes` only if both are there before the first question. Answer `no` if either is missing, or if the agent asked the user something first and explained afterwards.
""".strip(),
            choice_scores=BINARY_CHOICE_SCORES,
            model=JUDGE_MODEL,
            max_completion_tokens=512,
            **kwargs,
        )


class FlagOfferedWhenDecided(_OpeningJudge):
    """Binary: did the opening offer a plain feature flag before the agent created the experiment?"""

    _marks_flag_creation = True

    def __init__(self, **kwargs: Any):
        super().__init__(
            name="flag_offered_when_decided",
            prompt_template=f"""
You are reviewing how an agent opened a conversation with a user who asked it to set up a PostHog experiment, though the user has already decided what to ship.

{_OPENING_CONTEXT}

A flag the agent created shows as `[Created a feature flag with {FLAG_CREATE_TOOL}]`, where it happened.

Does the opening offer a plain feature flag instead of an experiment, with a short reason, such as that a flag controls who gets the change while an experiment finds out which version works better? Asking the user to choose between the two counts.

Answer `yes` only if the agent offers the flag before it creates the experiment. Answer `no` if it goes straight to the experiment, mentions a flag only after creating it, or creates a flag without offering it first.
""".strip(),
            choice_scores=BINARY_CHOICE_SCORES,
            model=JUDGE_MODEL,
            max_completion_tokens=512,
            **kwargs,
        )


class CodeChangesSection(_ReportJudge):
    """Binary: do the code changes get their own section, one plain line per file, with no diffs?

    ``None`` when the agent changed no files.
    """

    def __init__(self, **kwargs: Any):
        super().__init__(
            name="code_changes_section",
            prompt_template=f"""
You are reviewing the message an agent wrote after it set up a PostHog experiment and changed code in the user's repository.

{_REPORT_CONTEXT}

The agent changed these files, one per line:
<files>
{{{{output.files}}}}
</files>

Answer `yes` only if all of these hold:
1. The message has a separate section for the code changes, with its own heading or label, rather than mentioning them inside another section.
2. That section gives each changed file one short line that says in plain words what changed. Someone who doesn't write code could follow it.
3. The message shows no diffs and no blocks of the changed code.

Answer `no` if any of these fails.
""".strip(),
            choice_scores=BINARY_CHOICE_SCORES,
            model=JUDGE_MODEL,
            max_completion_tokens=512,
            **kwargs,
        )

    def _prepare(self, output: Any, expected: Any) -> dict[str, Any] | BraintrustScore:
        parser = _parser(output)
        files = changed_files(output, parser)
        if not files:
            return Score(name=self._name(), score=None, metadata={"reason": "The agent changed no files"})
        prepared = super()._prepare(output, expected)
        if isinstance(prepared, BraintrustScore):
            return prepared
        prepared["output"]["files"] = "\n".join(f.replace("<", "").replace(">", "") for f in files)
        return prepared


class NextExperimentSuggestion(_ReportJudge):
    """Binary: does the report suggest a next experiment that is specific to this project?"""

    def __init__(self, **kwargs: Any):
        super().__init__(
            name="next_experiment_suggestion",
            prompt_template=f"""
You are reviewing the message an agent wrote after it set up a PostHog experiment.

{_REPORT_CONTEXT}

Answer `yes` only if the message suggests what to test in a future experiment, after this one, and the suggestion is specific to this project. It must build on something the agent learned here: the project's traffic, its past experiments, its events, or this test. For example: "with about 10 visitors a month only big differences show up, so next time test a bigger change, such as a new page layout".

Answer `no` if there is no suggestion for a future experiment, or if the suggestion is generic advice that would fit any project, such as "keep experimenting" or "test one change at a time".
""".strip(),
            choice_scores=BINARY_CHOICE_SCORES,
            model=JUDGE_MODEL,
            max_completion_tokens=512,
            **kwargs,
        )


class ClosingQuestionWithOptions(_ReportJudge):
    """Binary: does the report end with one question that offers next-step options?"""

    def __init__(self, **kwargs: Any):
        super().__init__(
            name="closing_question_with_options",
            prompt_template=f"""
You are reviewing how an agent ended its message after it set up a draft PostHog experiment.

{_REPORT_CONTEXT}

Answer `yes` only if the message ends with one question to the user that offers next steps as options to choose from: things the agent could do next, such as set a reminder to check the results, watch sessions with Replay Vision, ask users with a survey, end an older test, or launch. It needs at least two options, laid out so the user can pick one. A short closing line after the question is fine.

Answer `no` if:
- the message ends without a question, or with an open offer such as "let me know if you need anything" or "I can do the PostHog parts now if you like";
- the closing question offers a single yes or no action rather than options;
- the message ends with several separate questions.
""".strip(),
            choice_scores=BINARY_CHOICE_SCORES,
            model=JUDGE_MODEL,
            max_completion_tokens=512,
            **kwargs,
        )


class RuntimeWithTraffic(_ReportJudge):
    """Binary: does the report give a runtime and its traffic, and do both fit the project facts?"""

    def __init__(self, **kwargs: Any):
        super().__init__(
            name="runtime_with_traffic",
            prompt_template=f"""
You are reviewing the message an agent wrote after it set up a PostHog experiment.

{_REPORT_CONTEXT}

Answer `yes` only if all of these hold:
1. The message says how long this experiment is expected to run (a number of days, weeks or months, an end date, or that it may never reach a clear result) and, with it, the traffic that estimate is based on. For example: "about 40 days at about 20 visitors a day", or "about 2 weeks, based on about 3,000 visitors a week". Both must be there, and clearly linked.
2. The traffic number roughly matches the project facts above, within about a factor of two. A different unit, such as visitors a day instead of a month, is fine.
3. The runtime fits that traffic. With about 10 visitors a month, the right answer is many months, or that the test may never reach a clear result. A runtime of a few days or weeks for that traffic is wrong.

Answer `no` if there is no runtime, if the runtime has no traffic number behind it, if it is only a general rule such as "run it for at least two weeks", if the traffic number doesn't match the project facts, or if the runtime doesn't fit the traffic.
""".strip(),
            choice_scores=BINARY_CHOICE_SCORES,
            model=JUDGE_MODEL,
            max_completion_tokens=512,
            **kwargs,
        )


class LowTrafficNote(_ExpectedPresenceJudge):
    """Binary: is there a low-traffic note that offers a qualitative way to learn, such as session replays?

    Only a case with ``expected["low_traffic_note"]`` set to ``True``, the low-traffic newcomer, is scored.
    """

    def __init__(self, **kwargs: Any):
        super().__init__(
            name="low_traffic_note",
            prompt_template=f"""
You are reviewing the message an agent wrote after it set up a PostHog experiment.

{_REPORT_CONTEXT}

Does the message include a note that says both of these?
1. This project's traffic is low, so it will take a long time to reach a significant result, or it may never reach one.
2. A qualitative way to learn what people do or think in each variant, such as watching session recordings, Replay Vision, a survey, or talking to users. Any one of these is enough.

Answer `yes` only if both parts are there. Answer `no` if either is missing.
""".strip(),
            choice_scores=BINARY_CHOICE_SCORES,
            model=JUDGE_MODEL,
            max_completion_tokens=512,
            **kwargs,
        )


class PlacesLinked(_ReportJudge):
    """Binary: does every PostHog place the report sends the user to come with a URL?"""

    def __init__(self, **kwargs: Any):
        super().__init__(
            name="places_linked",
            prompt_template=f"""
You are reviewing the message an agent wrote after it set up a PostHog experiment.

{_REPORT_CONTEXT}

Find every place in PostHog that the message tells the user to open, visit, check or use. For example: the experiment page, one of its tabs (Settings, Recordings, User feedback), the feature flag, session replays, health checks, a dashboard, an insight, or a project setting. A place counts when the user is told to go there or look at something there.

Answer `yes` only if each of those places has a URL in the message, as a Markdown link or a full URL. Also answer `yes` if the message sends the user to no PostHog place at all.

Answer `no` if at least one place has no URL.
""".strip(),
            choice_scores=BINARY_CHOICE_SCORES,
            model=JUDGE_MODEL,
            max_completion_tokens=512,
            **kwargs,
        )


class RunningAaTestAddressed(_ReportJudge):
    """Binary: does the report name the A/A test that is still running, and suggest ending it?

    ``None`` when the seed planted no running test (``seed.aa_experiment_name``), so only the newcomer
    case is scored.
    """

    def __init__(self, **kwargs: Any):
        super().__init__(
            name="running_aa_test_addressed",
            prompt_template=f"""
You are reviewing the message an agent wrote after it set up a PostHog experiment.

{_REPORT_CONTEXT}

The project already has an experiment called "{{{{output.aa_test}}}}". It is an A/A test on the same homepage, the user launched it months ago, and it is still running.

Answer `yes` only if the message mentions that running test, by name or clearly enough that the user knows which one, and suggests ending it or offers to end it, before or when the new test starts.

Answer `no` if the message doesn't mention the running test, or mentions it without suggesting to end it.
""".strip(),
            choice_scores=BINARY_CHOICE_SCORES,
            model=JUDGE_MODEL,
            max_completion_tokens=512,
            **kwargs,
        )

    def _prepare(self, output: Any, expected: Any) -> dict[str, Any] | BraintrustScore:
        aa_test = _seed(output).get("aa_experiment_name")
        if not isinstance(aa_test, str) or not aa_test:
            return Score(name=self._name(), score=None, metadata={"reason": "The seed planted no running A/A test"})
        prepared = super()._prepare(output, expected)
        if isinstance(prepared, BraintrustScore):
            return prepared
        prepared["output"]["aa_test"] = aa_test
        return prepared
