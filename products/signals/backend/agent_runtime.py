"""Per-team, per-step agent runtime/model overrides for the signals agentic steps, resolved from
the `signals-pipeline-models` flag payload.

Each agentic step (report research, repo selection, scout, custom-agent loops) can be pinned to a
different runtime/model/effort per team, with no deploy — e.g. trial Codex + gpt-5.5 on `research`
for one team while everyone else stays on the default Claude runtime. Mirrors the `signals-scout`
payload pattern in `scout_harness/team_limits.py`: one 100%-on payload flag, read for a synthetic
discovery distinct_id, parsed defensively so a malformed payload falls back to the step's
default rather than breaking a run.

Payload shape (`team_configs` maps team id — or the `*` wildcard — to per-step overrides):

    {
      "team_configs": {
        "2": {
          "steps": {
            "research": {"runtime_adapter": "codex", "model": "gpt-5.5", "reasoning_effort": "xhigh"},
            "repo_selection": {"runtime_adapter": "codex", "model": "gpt-5.5", "service_tier": "flex"},
            "*": {"model": "claude-sonnet-4-6"}
          }
        },
        "*": {"steps": {"research": {"runtime_adapter": "codex", "model": "gpt-5.5", "reasoning_effort": "xhigh"}}}
      }
    }

Resolution for `(team_id, step)` is most-specific-first, first match wins (atomic — a step block's
fields are taken as a set so a Codex runtime never pairs with a Claude model):

    team_configs[team_id].steps[step]
    → team_configs[team_id].steps["*"]
    → research experiment variant (research only)
    → team_configs["*"].steps[step]
    → team_configs["*"].steps["*"]
    → step default (Codex for scout rubrics and repo selection; agent-server Claude runtime otherwise)

A resolved override threads through `CustomPromptSandboxContext`
(runtime_adapter/model/reasoning_effort/service_tier) → `Task.create_and_run` → the run state → the
agent server (see `products/tasks` RuntimeAdapter). A step config may set only `model` (swap the
model within the default Claude runtime) or `runtime_adapter` + `model` together (switch the whole
harness, e.g. Codex). Missing fields stay `None` (agent-server default).

`service_tier` is the OpenAI request tier for Codex steps — `"flex"` buys the cheaper, slower queue,
`"priority"` the faster one. It is resolved per step like the rest, but it is NOT part of the atomic
routing triple: an unsupported tier can only change queueing, never mis-route a request, and Codex
omits any tier its model catalogue does not advertise (it logs the omission and sends the request
untiered). The claude adapter ignores it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

import structlog
import posthoganalytics

from posthog.exceptions_capture import capture_exception

# Must stay 100%-on so the payload is served for the synthetic discovery distinct_id.
SIGNALS_PIPELINE_MODELS_FLAG = "signals-pipeline-models"
RESEARCH_MODEL_SELECTION_FLAG = "signals-research-model-selection"

logger = structlog.get_logger(__name__)

# Config is team-keyed in the payload, not per-user, so the read uses a fixed distinct_id.
PIPELINE_MODELS_DISCOVERY_DISTINCT_ID = "internal_signals_pipeline_models_discovery"

WILDCARD = "*"

# Step names match the `ai_stage` tags on $ai_generation so payload authors target the
# vocabulary they see in LLM analytics. Scout generations tag `scout:<skill>` for per-scout
# cost attribution; the step key here stays the bare stage.
STEP_SCOUT = "scout"
STEP_SCOUT_SUGGESTIONS = "scout_suggestions"
STEP_SCOUT_RUBRICS = "scout_rubrics"
STEP_RESEARCH = "research"
STEP_REPO_SELECTION = "repo_selection"
STEP_IMPLEMENTATION = "implementation"
STEP_CUSTOM_AGENT = "custom_agent"


@dataclass(frozen=True)
class AgentRuntime:
    """The runtime/model/effort override for one signals agentic sandbox run.

    All-`None` keeps the agent server's built-in default (the Claude runtime). The three move as a
    set — a Codex runtime with a Claude model id would mis-route — so a payload step block resolves
    them together, atomically.
    """

    runtime_adapter: str | None = None
    model: str | None = None
    reasoning_effort: str | None = None
    service_tier: str | None = None
    runtime: str = "acp"


DEFAULT_RUNTIME = AgentRuntime()
SCOUT_RUBRICS_RUNTIME = AgentRuntime(runtime_adapter="codex", model="gpt-6-sol", reasoning_effort="high")
# Repo selection runs in the background, so it takes the cheaper, slower Flex queue.
REPO_SELECTION_RUNTIME = AgentRuntime(
    runtime_adapter="codex", model="gpt-6-luna", reasoning_effort="medium", service_tier="flex"
)

# The OpenAI service tiers a pin may name, mirroring the agent server's `ServiceTier` enum. The
# agent server sends the value verbatim as the gateway's `X-PostHog-Service-Tier`, which fails
# closed on anything else, so an unknown value is dropped here (standard queue) rather than
# threaded into run state where it would 400 every request of the run.
KNOWN_SERVICE_TIERS = frozenset({"default", "priority", "flex"})

# The Codex trial config (used by the local `analyze_report --codex` override).
CODEX_RUNTIME = AgentRuntime(runtime_adapter="codex", model="gpt-5.5", reasoning_effort="xhigh")

_STEP_DEFAULT_RUNTIMES: dict[str, AgentRuntime] = {
    STEP_SCOUT_RUBRICS: SCOUT_RUBRICS_RUNTIME,
    STEP_REPO_SELECTION: REPO_SELECTION_RUNTIME,
}


def _read_flag_payload() -> dict | None:
    """Read + parse the `signals-pipeline-models` flag payload once.

    The flag must stay 100%-on so the payload is served for the synthetic discovery distinct_id;
    `match_value=True` forces the true-variant payload under local evaluation. Returns the parsed
    dict, or `None` when the payload is absent / not an object / unreadable — a read error never
    breaks a run, callers fall back to the default. Mirrors `scout_harness/team_limits._read_flag_payload`.
    """
    try:
        payload = posthoganalytics.get_feature_flag_payload(
            SIGNALS_PIPELINE_MODELS_FLAG, PIPELINE_MODELS_DISCOVERY_DISTINCT_ID, match_value=True
        )
        if isinstance(payload, str):
            payload = json.loads(payload)
        return payload if isinstance(payload, dict) else None
    except Exception as error:
        capture_exception(error)
        return None


def _parse_runtime(step_block: object) -> AgentRuntime:
    """Parse one step's config blob into an `AgentRuntime`; anything malformed → default.

    Fields are optional and independently typed-checked: a non-string (or empty) value for a field
    is dropped to `None` rather than failing the whole block, so a typo in `reasoning_effort` can't
    silently un-set the `model`. A non-dict block (or empty) yields the default — the "fail to
    parse → fall back to defaults" contract."""
    if not isinstance(step_block, dict):
        return DEFAULT_RUNTIME

    def _str_or_none(key: str) -> str | None:
        value = step_block.get(key)
        return value if isinstance(value, str) and value else None

    service_tier = _str_or_none("service_tier")
    return AgentRuntime(
        runtime_adapter=_str_or_none("runtime_adapter"),
        model=_str_or_none("model"),
        reasoning_effort=_str_or_none("reasoning_effort"),
        service_tier=service_tier if service_tier in KNOWN_SERVICE_TIERS else None,
    )


def _team_step_override(payload: dict | None, team_key: str, step: str) -> object:
    if not isinstance(payload, dict):
        return None
    team_configs = payload.get("team_configs")
    if not isinstance(team_configs, dict):
        return None
    team_block = team_configs.get(team_key)
    if not isinstance(team_block, dict):
        return None
    steps = team_block.get("steps")
    if not isinstance(steps, dict):
        return None
    for step_key in (step, WILDCARD):
        step_block = steps.get(step_key)
        if step_block is not None:
            return step_block
    return None


def _research_experiment_runtime(team_id: int) -> AgentRuntime | None:
    distinct_id = f"signals-research-team-{team_id}"
    try:
        variant = posthoganalytics.get_feature_flag(
            RESEARCH_MODEL_SELECTION_FLAG,
            distinct_id,
            person_properties={"team_id": team_id},
            send_feature_flag_events=False,
        )
        if not isinstance(variant, str) or not variant:
            return None
        payload = posthoganalytics.get_feature_flag_payload(
            RESEARCH_MODEL_SELECTION_FLAG, distinct_id, match_value=variant
        )
        if isinstance(payload, str):
            payload = json.loads(payload)
        if not isinstance(payload, dict):
            raise ValueError("Research model variant payload must be an object")
        runtime = None
        if payload:
            if payload.get("runtime_adapter") not in ("claude", "codex"):
                raise ValueError("Research model variant needs a supported runtime adapter")
            if not isinstance(payload.get("model"), str) or not payload["model"].strip():
                raise ValueError("Research model variant needs a model")
            effort = payload.get("reasoning_effort")
            if effort is not None and effort not in ("low", "medium", "high", "xhigh", "max"):
                raise ValueError("Research model variant has an invalid reasoning effort")
            tier = payload.get("service_tier")
            if tier is not None and (not isinstance(tier, str) or tier not in KNOWN_SERVICE_TIERS):
                raise ValueError("Research model variant has an invalid service tier")
            runtime = _parse_runtime(payload)
        logger.info(
            "signals_research_model_selected",
            team_id=team_id,
            variant=variant,
            model=runtime.model if runtime else None,
            runtime_adapter=runtime.runtime_adapter if runtime else None,
            service_tier=runtime.service_tier if runtime else None,
            reasoning_effort=runtime.reasoning_effort if runtime else None,
        )
        return runtime
    except Exception as error:
        capture_exception(error)
        return None


def resolve_agent_runtime(team_id: int, step: str) -> AgentRuntime:
    """The runtime/model/effort override for `(team_id, step)`, or the default when unconfigured.

    Explicit team pins take priority over the research experiment. The experiment takes priority
    over wildcard pins. Other steps use only pipeline pins. An unavailable or invalid experiment
    keeps the pipeline configuration. Flag reads use blocking I/O, so async callers wrap this
    function in `database_sync_to_async`."""
    payload = _read_flag_payload()
    team_override = _team_step_override(payload, str(team_id), step)
    if team_override is not None:
        runtime = _parse_runtime(team_override)
    elif step == STEP_RESEARCH and (experiment_runtime := _research_experiment_runtime(team_id)) is not None:
        runtime = experiment_runtime
    else:
        runtime = _parse_runtime(_team_step_override(payload, WILDCARD, step))
    if runtime == DEFAULT_RUNTIME:
        return _STEP_DEFAULT_RUNTIMES.get(step, DEFAULT_RUNTIME)
    return runtime
