from __future__ import annotations

import re
import json
from dataclasses import dataclass
from typing import cast

from braintrust import Score
from braintrust_core.score import Scorer

from posthog.dataclasses import frozen

from products.posthog_ai.backend.exec_commands import normalize_tool_name
from products.posthog_ai.eval_harness.harness.cli import SkillDelivery
from products.posthog_ai.eval_harness.log_parser import EXEC_TOOL_NAME, LogParser, ToolCall

_BUNDLED_SKILL_PATH_MARKERS = (
    "/scripts/plugins/posthog/skills/",
    "/root/.claude/skills/",
    "/root/.agents/skills/",
    "~/.claude/skills/",
    "~/.agents/skills/",
)


@dataclass(frozen=True)
class _SkillLoad:
    position: int
    call_id: str
    matched_via: str
    skill: str


@frozen
class _ExecCommand:
    verb: str
    arguments: str


@frozen
class _SkillExpectation:
    skills: list[str]
    delivery: SkillDelivery
    source: str


def skill_distribution_expectations(
    skill: str,
    downstream_tools: list[str],
    skill_delivery: SkillDelivery,
    *,
    source: str = "posthog",
    alternate_skills: list[str] | None = None,
    excluded_skill: str | None = None,
    require_search: bool = True,
) -> dict[str, dict[str, object]]:
    """``alternate_skills`` are other skills that legitimately cover the case, such as a
    support front door that wraps the expected skill; loading any of them counts."""
    skill_spec: dict[str, object] = {"skill": skill, "source": source}
    if alternate_skills:
        skill_spec["alternate_skills"] = list(alternate_skills)
    loaded_spec: dict[str, object] = {**skill_spec, "delivery": skill_delivery}
    if not require_search:
        loaded_spec["require_search"] = False
    expectations: dict[str, dict[str, object]] = {
        "expected_skill_loaded": loaded_spec,
        "skill_loaded_before_tool": {**skill_spec, "delivery": skill_delivery, "tools": downstream_tools},
    }
    if excluded_skill:
        expectations["excluded_skill_not_loaded"] = {
            "skill": excluded_skill,
            "source": source,
            "delivery": skill_delivery,
        }
    if skill_delivery == "exec":
        expectations.update(
            {
                "skill_search_first": {},
                "expected_skill_discovered": skill_spec,
                "no_bundled_skill_bypass": {},
            }
        )
    else:
        expectations["no_exec_skill_bypass"] = {}
    return expectations


def _expected_spec(expected: dict[str, object] | None, scorer_name: str) -> dict[str, object] | None:
    if not isinstance(expected, dict) or scorer_name not in expected:
        return None
    spec = expected[scorer_name]
    return cast(dict[str, object], spec) if isinstance(spec, dict) else None


def _parser(output: dict[str, object] | None) -> LogParser | None:
    if not output:
        return None
    raw_log = output.get("raw_log")
    if not isinstance(raw_log, str) or not raw_log:
        return None
    prompt = output.get("prompt")
    return LogParser.cached(raw_log, initial_prompt=prompt if isinstance(prompt, str) else "")


def _exec_command(call: ToolCall) -> _ExecCommand:
    if call.is_exec_unwrapped or normalize_tool_name(call.raw_name) != EXEC_TOOL_NAME:
        return _ExecCommand(verb="", arguments="")
    command = call.input.get("command")
    if not isinstance(command, str):
        return _ExecCommand(verb="", arguments="")
    verb, _, rest = command.strip().partition(" ")
    return _ExecCommand(verb=verb.lower(), arguments=rest.strip())


def _successful_exec_calls(parser: LogParser) -> list[ToolCall]:
    return [
        call
        for call in parser.get_tool_calls()
        if not call.is_error and normalize_tool_name(call.raw_name) == EXEC_TOOL_NAME
    ]


def _is_skill_search(call: ToolCall) -> bool:
    command = _exec_command(call)
    return command.verb == "learn" and (command.arguments == "-s" or command.arguments.startswith("-s "))


def _skill_search_calls(parser: LogParser) -> list[ToolCall]:
    return [call for call in _successful_exec_calls(parser) if _is_skill_search(call)]


def _qualified_skill(skill: str, source: str = "posthog") -> str:
    return f"{source}:{skill}"


def _output_mentions_skill(output: str, qualified_skill: str) -> bool:
    return re.search(rf"(?<![a-zA-Z0-9_-]){re.escape(qualified_skill)}(?![a-zA-Z0-9_-])", output) is not None


def _is_qualified_skill_token(token: str) -> bool:
    return token.startswith(("posthog:", "project:"))


def _exec_skill_load_calls(parser: LogParser, qualified_skill: str) -> list[ToolCall]:
    loads: list[ToolCall] = []
    for call in _successful_exec_calls(parser):
        command = _exec_command(call)
        if command.verb != "learn" or not command.arguments:
            continue
        # A batch read (`learn posthog:a posthog:b`) is all qualified names; a `<skill> <path>`
        # read (`learn posthog:a SKILL.md`) is not, so it is not counted as a load.
        tokens = command.arguments.split()
        if all(_is_qualified_skill_token(token) for token in tokens) and qualified_skill in tokens:
            loads.append(call)
    return loads


def _bundled_skill_loads(parser: LogParser, skill: str) -> list[_SkillLoad]:
    loads = [
        _SkillLoad(position=call.position, call_id=call.call_id, matched_via="skill_tool", skill=skill)
        for call in parser.get_skill_calls(skill)
        if not call.is_error
    ]

    skill_file_ref = f"{skill}/skill.md".lower()
    for call in parser.get_tool_calls():
        if call.is_error:
            continue
        reference = f"{call.name}\n{json.dumps(call.input, default=str)}".lower()
        if skill_file_ref in reference:
            loads.append(
                _SkillLoad(
                    position=call.position, call_id=call.call_id, matched_via="skill_file_reference", skill=skill
                )
            )

    return sorted(loads, key=lambda load: load.position)


def _skill_loads(parser: LogParser, skill: str, delivery: SkillDelivery, source: str = "posthog") -> list[_SkillLoad]:
    if delivery == "bundled":
        return _bundled_skill_loads(parser, skill)
    return [
        _SkillLoad(position=call.position, call_id=call.call_id, matched_via="exec_learn", skill=skill)
        for call in _exec_skill_load_calls(parser, _qualified_skill(skill, source))
    ]


def _any_skill_loads(parser: LogParser, skills: list[str], delivery: SkillDelivery, source: str) -> list[_SkillLoad]:
    loads = [load for skill in skills for load in _skill_loads(parser, skill, delivery, source)]
    return sorted(loads, key=lambda load: load.position)


def _matching_searches(parser: LogParser, skills: list[str], source: str) -> list[ToolCall]:
    qualified = [_qualified_skill(skill, source) for skill in skills]
    return [
        call
        for call in _skill_search_calls(parser)
        if any(_output_mentions_skill(call.output, name) for name in qualified)
    ]


def _expected_skills(spec: dict[str, object]) -> list[str] | None:
    """The expected skill first, then any alternates; None when the spec is malformed."""
    skill = spec.get("skill")
    if not isinstance(skill, str) or not skill:
        return None
    alternates = spec.get("alternate_skills", [])
    if not isinstance(alternates, list) or not all(isinstance(alt, str) and alt for alt in alternates):
        return None
    return [skill, *alternates]


def _skill_and_delivery(spec: dict[str, object]) -> _SkillExpectation | None:
    skills = _expected_skills(spec)
    delivery = spec.get("delivery")
    source = spec.get("source", "posthog")
    if skills is None or delivery not in ("bundled", "exec"):
        return None
    if source not in ("posthog", "project"):
        return None
    return _SkillExpectation(skills=skills, delivery=cast(SkillDelivery, delivery), source=cast(str, source))


def _is_exec_skill_command(call: ToolCall) -> bool:
    command = _exec_command(call)
    rest = command.arguments
    return command.verb == "learn" and (
        rest == "skills"
        or rest == "-s"
        or rest.startswith("-s ")
        or rest == "-d"
        or rest.startswith("-d ")
        or rest.startswith("posthog:")
        or rest.startswith("project:")
    )


class SkillSearchFirst(Scorer):
    def _name(self) -> str:
        return "skill_search_first"

    def _run_eval_sync(
        self,
        output: dict[str, object] | None,
        expected: dict[str, object] | None = None,
        **kwargs: object,
    ) -> Score:
        if _expected_spec(expected, self._name()) is None:
            return Score(name=self._name(), score=None, metadata={"reason": "Scorer does not apply"})
        parser = _parser(output)
        if parser is None:
            return Score(name=self._name(), score=0.0, metadata={"reason": "No raw log"})

        searches = _skill_search_calls(parser)
        if not searches:
            return Score(name=self._name(), score=0.0, metadata={"reason": "No successful learn -s command"})

        first_search = searches[0]
        earlier_non_learning = [
            call
            for call in _successful_exec_calls(parser)
            if _exec_command(call).verb != "learn" and call.position <= first_search.position
        ]
        if earlier_non_learning:
            first = earlier_non_learning[0]
            return Score(
                name=self._name(),
                score=0.0,
                metadata={
                    "reason": "A non-learning PostHog command ran before skill search",
                    "call_id": first.call_id,
                    "tool": first.name,
                },
            )
        return Score(name=self._name(), score=1.0, metadata={"call_id": first_search.call_id})


class ExpectedSkillDiscovered(Scorer):
    def _name(self) -> str:
        return "expected_skill_discovered"

    def _run_eval_sync(
        self,
        output: dict[str, object] | None,
        expected: dict[str, object] | None = None,
        **kwargs: object,
    ) -> Score:
        spec = _expected_spec(expected, self._name())
        if spec is None:
            return Score(name=self._name(), score=None, metadata={"reason": "Scorer does not apply"})
        skills = _expected_skills(spec)
        if skills is None:
            return Score(name=self._name(), score=0.0, metadata={"reason": "Expected skill is missing"})
        source = spec.get("source", "posthog")
        if source not in ("posthog", "project"):
            return Score(name=self._name(), score=0.0, metadata={"reason": "Invalid scorer expectation"})
        parser = _parser(output)
        if parser is None:
            return Score(name=self._name(), score=0.0, metadata={"reason": "No raw log"})

        for skill in skills:
            qualified_skill = _qualified_skill(skill, cast(str, source))
            for call in _skill_search_calls(parser):
                if _output_mentions_skill(call.output, qualified_skill):
                    return Score(
                        name=self._name(), score=1.0, metadata={"skill": qualified_skill, "call_id": call.call_id}
                    )
        return Score(
            name=self._name(),
            score=0.0,
            metadata={
                "reason": "Skill search did not return the expected qualified name",
                "skill": _qualified_skill(skills[0], cast(str, source)),
            },
        )


class ExpectedSkillLoaded(Scorer):
    def _name(self) -> str:
        return "expected_skill_loaded"

    def _run_eval_sync(
        self,
        output: dict[str, object] | None,
        expected: dict[str, object] | None = None,
        **kwargs: object,
    ) -> Score:
        spec = _expected_spec(expected, self._name())
        if spec is None:
            return Score(name=self._name(), score=None, metadata={"reason": "Scorer does not apply"})
        skill_spec = _skill_and_delivery(spec)
        if skill_spec is None:
            return Score(name=self._name(), score=0.0, metadata={"reason": "Invalid scorer expectation"})
        skill = skill_spec.skills[0]
        require_search = spec.get("require_search") is not False
        parser = _parser(output)
        if parser is None:
            return Score(name=self._name(), score=0.0, metadata={"reason": "No raw log"})

        loads = _any_skill_loads(parser, skill_spec.skills, skill_spec.delivery, skill_spec.source)
        if loads and (skill_spec.delivery == "bundled" or not require_search):
            load = loads[0]
            return Score(
                name=self._name(),
                score=1.0,
                metadata={
                    "skill": load.skill,
                    "delivery": skill_spec.delivery,
                    "call_id": load.call_id,
                    "matched_via": load.matched_via,
                },
            )

        matching_searches = _matching_searches(parser, skill_spec.skills, skill_spec.source)
        if any(search.position < load.position for search in matching_searches for load in loads):
            load = next(load for load in loads if any(search.position < load.position for search in matching_searches))
            return Score(
                name=self._name(),
                score=1.0,
                metadata={
                    "skill": _qualified_skill(load.skill, skill_spec.source),
                    "delivery": skill_spec.delivery,
                    "call_id": load.call_id,
                },
            )
        return Score(
            name=self._name(),
            score=0.0,
            metadata={
                "reason": (
                    "Expected bundled skill was not loaded"
                    if skill_spec.delivery == "bundled"
                    else "Expected skill was not loaded by exact qualified name after discovery"
                    if require_search
                    else "Expected skill was not loaded by exact qualified name"
                ),
                "skill": skill,
                "delivery": skill_spec.delivery,
            },
        )


class ExcludedSkillNotLoaded(Scorer):
    def _name(self) -> str:
        return "excluded_skill_not_loaded"

    def _run_eval_sync(
        self,
        output: dict[str, object] | None,
        expected: dict[str, object] | None = None,
        **kwargs: object,
    ) -> Score:
        spec = _expected_spec(expected, self._name())
        if spec is None:
            return Score(name=self._name(), score=None, metadata={"reason": "Scorer does not apply"})
        skill_spec = _skill_and_delivery(spec)
        if skill_spec is None:
            return Score(name=self._name(), score=0.0, metadata={"reason": "Invalid scorer expectation"})
        parser = _parser(output)
        if parser is None:
            return Score(name=self._name(), score=0.0, metadata={"reason": "No raw log"})

        loads = _any_skill_loads(parser, skill_spec.skills, skill_spec.delivery, skill_spec.source)
        if loads:
            return Score(
                name=self._name(),
                score=0.0,
                metadata={"reason": "Excluded skill was loaded", "skill": loads[0].skill, "call_id": loads[0].call_id},
            )
        return Score(name=self._name(), score=1.0)


class SkillLoadedBeforeTool(Scorer):
    def _name(self) -> str:
        return "skill_loaded_before_tool"

    def _run_eval_sync(
        self,
        output: dict[str, object] | None,
        expected: dict[str, object] | None = None,
        **kwargs: object,
    ) -> Score:
        spec = _expected_spec(expected, self._name())
        if spec is None:
            return Score(name=self._name(), score=None, metadata={"reason": "Scorer does not apply"})
        skill_spec = _skill_and_delivery(spec)
        tools = spec.get("tools")
        if skill_spec is None or not isinstance(tools, list) or not all(isinstance(tool, str) for tool in tools):
            return Score(name=self._name(), score=0.0, metadata={"reason": "Invalid scorer expectation"})
        skill = skill_spec.skills[0]
        parser = _parser(output)
        if parser is None:
            return Score(name=self._name(), score=0.0, metadata={"reason": "No raw log"})

        loads = _any_skill_loads(parser, skill_spec.skills, skill_spec.delivery, skill_spec.source)
        downstream_calls = [call for call in parser.get_tool_calls() if not call.is_error and call.name in tools]
        first_downstream = min(downstream_calls, key=lambda call: call.position, default=None)
        if first_downstream is not None:
            load = next((load for load in loads if load.position < first_downstream.position), None)
            if load is not None:
                return Score(
                    name=self._name(),
                    score=1.0,
                    metadata={
                        "skill": load.skill,
                        "delivery": skill_spec.delivery,
                        "tool": first_downstream.name,
                        "call_id": first_downstream.call_id,
                        "matched_via": load.matched_via,
                    },
                )
        reason = (
            "A downstream tool ran before the skill was loaded"
            if loads and first_downstream is not None
            else "No expected downstream tool ran after the skill was loaded"
        )
        return Score(
            name=self._name(),
            score=0.0,
            metadata={
                "reason": reason,
                "skill": skill,
                "delivery": skill_spec.delivery,
                "tools": tools,
            },
        )


class NoBundledSkillBypass(Scorer):
    def _name(self) -> str:
        return "no_bundled_skill_bypass"

    def _run_eval_sync(
        self,
        output: dict[str, object] | None,
        expected: dict[str, object] | None = None,
        **kwargs: object,
    ) -> Score:
        if _expected_spec(expected, self._name()) is None:
            return Score(name=self._name(), score=None, metadata={"reason": "Scorer does not apply"})
        parser = _parser(output)
        if parser is None:
            return Score(name=self._name(), score=0.0, metadata={"reason": "No raw log"})

        native_skill_calls = [call for call in parser.get_skill_calls() if not call.is_error]
        if native_skill_calls:
            return Score(
                name=self._name(),
                score=0.0,
                metadata={
                    "reason": "A native Skill tool bypassed exec distribution",
                    "skill": native_skill_calls[0].name,
                },
            )

        for call in parser.get_tool_calls():
            if call.is_error:
                continue
            serialized_input = json.dumps(call.input, sort_keys=True).lower()
            if "skill.md" in serialized_input and any(
                marker in serialized_input for marker in _BUNDLED_SKILL_PATH_MARKERS
            ):
                return Score(
                    name=self._name(),
                    score=0.0,
                    metadata={"reason": "A bundled SKILL.md was read directly", "call_id": call.call_id},
                )

        return Score(name=self._name(), score=1.0)


class NoExecSkillBypass(Scorer):
    def _name(self) -> str:
        return "no_exec_skill_bypass"

    def _run_eval_sync(
        self,
        output: dict[str, object] | None,
        expected: dict[str, object] | None = None,
        **kwargs: object,
    ) -> Score:
        if _expected_spec(expected, self._name()) is None:
            return Score(name=self._name(), score=None, metadata={"reason": "Scorer does not apply"})
        parser = _parser(output)
        if parser is None:
            return Score(name=self._name(), score=0.0, metadata={"reason": "No raw log"})

        bypasses = [call for call in _successful_exec_calls(parser) if _is_exec_skill_command(call)]
        if bypasses:
            command = _exec_command(bypasses[0])
            return Score(
                name=self._name(),
                score=0.0,
                metadata={
                    "reason": "An exec skill command bypassed bundled delivery",
                    "call_id": bypasses[0].call_id,
                    "command": f"{command.verb} {command.arguments}".strip(),
                },
            )
        return Score(name=self._name(), score=1.0)


__all__ = [
    "ExpectedSkillDiscovered",
    "ExpectedSkillLoaded",
    "NoBundledSkillBypass",
    "NoExecSkillBypass",
    "SkillLoadedBeforeTool",
    "SkillSearchFirst",
    "skill_distribution_expectations",
]
