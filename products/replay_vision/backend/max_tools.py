from collections import Counter
from typing import TYPE_CHECKING, Any, ClassVar, Self

from django.utils import timezone

import structlog
from langchain_core.runnables import RunnableConfig
from posthoganalytics import capture_exception
from pydantic import BaseModel, Field
from rest_framework.exceptions import Throttled

from posthog.schema import MaxRecordingUniversalFilters

from posthog.clickhouse.client.connection import ClickHouseUser
from posthog.dataclasses import frozen
from posthog.event_usage import EventSource, report_user_action
from posthog.exceptions import QuotaLimitExceeded
from posthog.models.scoping import team_scope
from posthog.models.team import Team
from posthog.models.user import User
from posthog.scopes.catalog import APIScopeObject
from posthog.sync import database_sync_to_async

from products.access_control.backend.facade.user_access_control import AccessControlLevel, UserAccessControl
from products.experiments.backend.facade.replay import targetable_experiments
from products.replay_vision.backend.api.scanners.scanner_serializer import ReplayScannerSerializer
from products.replay_vision.backend.billing import CREDITS_PER_DOLLAR, observation_credits_for_model
from products.replay_vision.backend.consent import is_ai_data_processing_approved
from products.replay_vision.backend.core.metrics import record_scanner_limit_reached
from products.replay_vision.backend.error_kinds import parse_error_reason
from products.replay_vision.backend.experiment_variants import experiment_variants_readout
from products.replay_vision.backend.facade.contracts import JsonValue
from products.replay_vision.backend.impact import compute_scanner_impact, create_affected_cohort
from products.replay_vision.backend.models.replay_observation import (
    ObservationStatus,
    ObservationVerdict,
    ReplayObservation,
)
from products.replay_vision.backend.models.replay_observation_request import (
    ObservationRequestSource,
    ReplayObservationRequest,
)
from products.replay_vision.backend.models.replay_scanner import ReplayScanner, ScannerModel, ScannerType
from products.replay_vision.backend.models.replay_scanner_sweep_state import load_sweep_state_or_default
from products.replay_vision.backend.observation_formatting import format_line, plain_snippet, read_output
from products.replay_vision.backend.observation_labels import RATED_EVENT, rate_observation
from products.replay_vision.backend.observation_requests import (
    InlineScanSpec,
    RequestSessionState,
    create_observation_request,
    request_progress,
    start_scans,
    stored_scans,
)
from products.replay_vision.backend.observation_stats import compute_observation_stats
from products.replay_vision.backend.queries.scanner_volume_estimate import (
    ESTIMATE_STALE_AFTER,
    PREVIEW_ESTIMATE_BUDGET,
    estimate_scanner_session_volume,
    project_monthly_observations,
)
from products.replay_vision.backend.quota import BillingSyncPending, compute_quota_snapshot, quota_state
from products.replay_vision.backend.scan_outcomes import OBSERVED_OUTCOMES, ScanOutcome, SessionScan
from products.replay_vision.backend.scanner_access import (
    accessible_observations,
    can_read_targeted_experiment,
    is_experiment_accessible,
    is_uuid,
    readable_observation_scanner_ids,
    scanner_for_reading_observations,
)
from products.replay_vision.backend.scanner_config import scanner_config_error
from products.replay_vision.backend.scanner_lifecycle import SCANNER_DELETED_EVENT, delete_scanner
from products.replay_vision.backend.scanner_query import SCANNER_QUERY_FILTER_KEYS
from products.replay_vision.backend.scanning import MAX_SESSIONS_PER_SCAN, RetryOutcome, retry_observation
from products.replay_vision.backend.scope.experiment import VariantsSource
from products.replay_vision.backend.scope.flag import scope_api_enabled
from products.replay_vision.backend.scope.load import experiment_id_of
from products.replay_vision.backend.search import (
    DEFAULT_SEARCH_LIMIT,
    MAX_SEARCH_LIMIT,
    ObservationSearchFilters,
    async_query_vector_for,
    search_observations,
)
from products.session_replay.backend.facade import api as session_replay_api

from ee.hogai.context.context import AssistantContextManager
from ee.hogai.tool import MaxTool
from ee.hogai.utils.types import AssistantState
from ee.hogai.utils.types.base import NodePath
from ee.hogai.utils.untrusted import as_untrusted_data, neutralize_markup

logger = structlog.get_logger(__name__)

DRAFT_PROMPT_TOOL_DESCRIPTION = """
Use this tool to write or improve the instruction prompt for the Replay Vision scanner the user is
currently configuring, then fill it into their configuration form.

# When to use
- The user is configuring a scanner and asks for help writing, drafting, or improving its prompt
- The user describes what they want a scanner to detect, summarize, classify, or score and wants that turned into a good prompt

# How to write a good scanner prompt
A scanner prompt is the instruction the model follows while watching a single session recording.
Write it as a direct, specific instruction grounded in observable behavior. The shape depends on the scanner type:
- monitor: a yes/no question about whether something happened (e.g. "Did the user fail to complete checkout?").
  State what counts as a yes, and ask for a one-sentence reason.
- classifier: an instruction to categorize the session along one dimension (e.g. by primary user intent).
  Describe the dimension; the tag vocabulary is configured separately, so don't list tags in the prompt.
- scorer: an instruction to rate the session on a single dimension (e.g. frustration).
  Describe what a low score versus a high score means; the numeric scale is configured separately.
- summarizer: an instruction for what the summary should focus on (e.g. the user's goal and the obstacles they hit).

Keep it concrete. Avoid vague adjectives, multi-part questions, and references to data the model cannot
observe in a recording (e.g. revenue, account tier).

# After drafting
Call this tool with the finished prompt — it fills the prompt field in the form the user is editing.
Then briefly explain the choices you made so the user can refine them.
"""


COMPARE_VARIANTS_TOOL_DESCRIPTION = """
Use this tool to compare an experiment scanner's results across the experiment's variants.

# When to use
- The user asks what users do differently in each variant of an experiment a scanner watches
- The user asks how many sessions or people each variant's observations cover

# What it returns
Per variant: observations, distinct people, median session length, and the rate the variant was
sampled at. When the scanner has a variant analysis scout, also each variant's themes and the
differences between variants. The live counts are the trusted numbers. The scout's counts are its own
reading, out of the summaries it read per variant. Balanced sampling gives a small variant a higher
rate, so even observation counts do not mean even traffic.
"""


SEARCH_OBSERVATIONS_TOOL_DESCRIPTION = """
Use this tool to find session recordings by the *meaning* of what Replay Vision scanners observed in them —
a semantic search over the model's reasoning, not exact keywords. Each match is a real session recording.

# When to use
- The user asks to find recordings/sessions *where* something happened or *because of* some behavior, bug, or
  theme (e.g. "find recordings where users struggled with checkout", "which sessions got a low score because of
  a broken button?")
- The user wants recordings whose observed reasoning mentions a concept, even if worded differently

# Scope
- Pass a `scanner_id` to search one specific scanner.
- When `scanner_id` is unset, the search defaults to the scanner the user is currently viewing; if they
  aren't on a scanner page it spans every Replay Vision scanner they can read.

Works for every scanner type (monitor, classifier, scorer, summarizer).

# Narrowing by exact result
Combine the semantic `query` with structured filters when the user names a concrete outcome. The filter is
applied first, then the semantic ranking runs only over the matching recordings — so always pass these when
the user states an exact result:
- `verdict` for monitor scanners (e.g. ["yes"] for "recordings that had a YES result because of ...")
- `tags` for classifier scanners (e.g. ["abandoned"] for "sessions classified as abandoned because of ...").
  Pass the tag as the user phrases it — matching is case/format-insensitive (e.g. "Frustrated Or Confused"
  matches the stored `frustrated_or_confused`).
- `min_score` / `max_score` for scorer scanners (e.g. max_score=0 for "scored 0 because of ...")
Put only the meaning in `query` (e.g. "broken checkout button"), and the exact outcome in these filters.

# What it returns
The best-matching observations, ranked by semantic closeness, each with its `observation_id`, its
`session_id` (the recording id), the scanner it came from, verdict/score/tags, and the reasoning snippet.
Cite the matching recordings and synthesize the reasons rather than restating each row.

Pass `observation_id` to label_replay_vision_observation and `session_id` to scan_replay_vision_sessions.
The two ids are not interchangeable.

The results are the closest matches by meaning, capped at `limit`. They are not every recording that
matches, and they are not the results of a scan you started: a search can return recordings from other
scans and leave out the ones you asked about. Don't count rates or totals from them; use
get_replay_vision_observation_stats for a scanner's exact counts. To read the recordings a
scan_replay_vision_sessions call covered, use get_replay_vision_scan_results with its scan id.

# Using the results
- Each line's date is when the recording happened. A recording from before a change (a deploy, a
  campaign, a redesign) shows the old flow. Say so, and don't use it to explain what happens now.
- `[at m:ss]` is a playback position in that recording. Quote it when you describe a moment, so the user
  can find it. If a line gives no time, say you don't have one rather than estimate it.
- Check that each line is about what the user asked before you cite it. A close match by meaning can
  describe a session that went fine.
- A snippet is the scanner's summary, not the full recording. Don't rule a cause in or out from snippets
  alone. Say what the observations show, and call anything beyond that a guess.
- When you turn results into a recommendation or into instructions for someone else, such as a coding
  agent, keep the same split. Write what the observations show as findings, and anything you inferred as
  a hypothesis to check first.
"""

VALID_SCANNER_TYPES = {t.value for t in ScannerType}


class DraftScannerPromptArgs(BaseModel):
    prompt: str = Field(description="The finished scanner instruction prompt to fill into the configuration form.")
    scanner_type: str | None = Field(
        default=None,
        description="The scanner type the prompt is for (monitor, classifier, scorer, or summarizer). "
        "Only required when not already available from context.",
    )


class ReplayVisionGatesMixin:
    """Shared gates for every Replay Vision tool.

    A plain mixin rather than a MaxTool subclass: `MaxTool.__init_subclass__` requires every subclass to
    carry a `name` registered in `AssistantTool`, so an abstract intermediate isn't expressible. Mixed in
    ahead of MaxTool, its `is_dangerous_operation` still wins the MRO.

    `needs_confirmation` defaults to True on purpose. `MaxTool.is_dangerous_operation` defaults to False, so
    a tool that spends the org's credits and forgets to override it charges them with no confirmation,
    and nothing downstream catches that: scanning.py starts the workflow either way. Inverting the
    default here makes the omission cost a needless prompt instead of a needless charge. Read-only tools
    opt out explicitly, with a reason.

    Spending credits is the usual reason to confirm but not the only one, which is why this isn't named
    after cost: deleting a scanner spends nothing and still asks, because it destroys observations the
    team already paid for.
    """

    needs_confirmation: ClassVar[bool] = True

    # Supplied by MaxTool, which every user of this mixin also inherits, so they are typed for the checker only.
    if TYPE_CHECKING:
        _user: User
        _team: Team

    async def is_dangerous_operation(self, **kwargs) -> bool:
        return self.needs_confirmation

    @database_sync_to_async
    def _consent_given(self) -> bool:
        return is_ai_data_processing_approved(self._team.id)

    @staticmethod
    def _no_ai_consent() -> tuple[str, dict[str, JsonValue]]:
        return (
            "This organization hasn't enabled AI analysis of recordings, which Replay Vision needs. "
            "An admin can turn it on in organization settings.",
            {"error": "no_ai_consent"},
        )


class _ToolAccess:
    """Access-gated lookups, kept off the tools so no model enters a signature the facade re-exports."""

    def __init__(self, team: Team, user_access_control: UserAccessControl) -> None:
        self._team = team
        self.user_access_control = user_access_control

    def scanner_for(self, scanner_id: str, level: AccessControlLevel = "editor") -> ReplayScanner | None:
        """A saved scanner this user may act on at `level`.

        Configured only: an inline scan's scanner is a throwaway the reaper may collect, so pointing a
        saved-scanner operation at one would target a row that can vanish underneath it.
        """
        if not is_uuid(scanner_id):
            return None
        scanner = (
            ReplayScanner.objects.filter(team_id=self._team.id, id=scanner_id).select_related("sweep_state").first()
        )
        if scanner is None or not self.user_access_control.check_access_level_for_object(scanner, level):
            return None
        load_sweep_state_or_default(scanner)
        return scanner

    def observation_for(self, observation_id: str, level: AccessControlLevel = "editor") -> ReplayObservation | None:
        """An observation this user may act on at `level`. Observations inherit their scanner's RBAC,
        and an experiment scanner's observations also need access to the experiment in their snapshot."""
        if not is_uuid(observation_id):
            return None
        observation = (
            ReplayObservation.objects.filter(team_id=self._team.id, id=observation_id).select_related("scanner").first()
        )
        if observation is None or not self.user_access_control.check_access_level_for_object(
            observation.scanner, level
        ):
            return None
        if not accessible_observations(
            self.user_access_control, self._team.id, ReplayObservation.objects.filter(pk=observation.pk)
        ).exists():
            return None
        return observation

    def scanner_for_reading(self, scanner_id: str) -> ReplayScanner | None:
        """A scanner whose observations this user may read, inline scans included.

        Observations inherit the scanner's RBAC, and an experiment scanner also needs access to its
        targeted experiment, so either miss reads as not-found.
        """
        scanner = scanner_for_reading_observations(self._team.id, scanner_id)
        if (
            scanner is None
            or not self.user_access_control.check_access_level_for_object(scanner, "viewer")
            or not can_read_targeted_experiment(self.user_access_control, self._team.id, scanner)
        ):
            return None
        return scanner


class DraftReplayVisionScannerPromptTool(ReplayVisionGatesMixin, MaxTool):
    # Reads and form-fills only; nothing here starts a scan.
    needs_confirmation: ClassVar[bool] = False
    name: str = "draft_replay_vision_scanner_prompt"
    description: str = DRAFT_PROMPT_TOOL_DESCRIPTION
    args_schema: type[BaseModel] = DraftScannerPromptArgs
    context_prompt_template: str = (
        "The user is editing the configuration for a Replay Vision {scanner_type} scanner. "
        "Its current prompt is:\n{current_prompt}"
    )

    def get_required_resource_access(self) -> list[tuple[APIScopeObject, AccessControlLevel]]:
        # Drafting writes into the scanner's configuration form, which requires editor access.
        return [("session_recording", "editor")]

    async def _arun_impl(self, prompt: str, scanner_type: str | None = None) -> tuple[str, dict[str, JsonValue]]:
        cleaned = prompt.strip()
        if not cleaned:
            return "No prompt to apply. Please provide the drafted prompt text.", {"error": "empty_prompt"}

        resolved_type = scanner_type or self.context.get("scanner_type")
        # Artifact is consumed by the frontend callback, which fills the prompt field in the form.
        return "Drafted a scanner prompt and filled it into the configuration form.", {
            "prompt": cleaned,
            "scanner_type": resolved_type if resolved_type in VALID_SCANNER_TYPES else None,
        }


class CompareVariantsArgs(BaseModel):
    scanner_id: str | None = Field(
        default=None,
        description="The experiment scanner to compare. Only required when not already available from context.",
    )


class CompareReplayVisionVariantsTool(ReplayVisionGatesMixin, MaxTool):
    # Reads only; nothing here starts a scan.
    needs_confirmation: ClassVar[bool] = False
    name: str = "compare_replay_vision_variants"
    description: str = COMPARE_VARIANTS_TOOL_DESCRIPTION
    args_schema: type[BaseModel] = CompareVariantsArgs

    def get_required_resource_access(self) -> list[tuple[APIScopeObject, AccessControlLevel]]:
        # The readout quotes observations, which expose recording content.
        return [("session_recording", "viewer")]

    async def _arun_impl(self, scanner_id: str | None = None) -> tuple[str, dict[str, JsonValue]]:
        resolved_id = scanner_id or self.context.get("scanner_id")
        if not resolved_id:
            return "No scanner specified. Please provide a scanner_id.", {"error": "invalid_context"}
        try:
            return await self._compare(str(resolved_id))
        except Exception as e:
            capture_exception(
                e,
                properties={"team_id": self._team.id, "user_id": self._user.id, "scanner_id": str(resolved_id)},
            )
            return "Something went wrong comparing the variants. Please try again.", {"error": "fetch_failed"}

    @database_sync_to_async
    def _compare(self, scanner_id: str) -> tuple[str, dict[str, JsonValue]]:
        scanner = scanner_for_reading_observations(self._team.id, scanner_id)
        if scanner is None:
            return f"Scanner {scanner_id} not found.", {"error": "not_found"}
        # The same gate as the variants endpoint: the scanner's RBAC and its experiment's access,
        # with a denied scanner reading as not-found.
        if not self.user_access_control.check_access_level_for_object(
            scanner, "viewer"
        ) or not can_read_targeted_experiment(self.user_access_control, self._team.id, scanner):
            return f"Scanner {scanner_id} not found.", {"error": "forbidden"}
        # The same gate as the variants endpoint: on the experiment the scanner watches, not its
        # type, so a scanner carrying its experiment in `scope` is answered rather than refused.
        if experiment_id_of(scanner) is None:
            return (
                f"That {scanner.scanner_type} scanner does not watch an experiment, so it has no variants.",
                {"error": "no_experiment_scope"},
            )

        # A tool runs outside a request, so the team scope the fail-closed observation reads need is set here.
        with team_scope(self._team.id):
            readout = experiment_variants_readout(scanner, access=self.user_access_control, viewer_id=self._user.id)
        # Variant keys and every theme are user-authored or derived from recordings, so all of it
        # stays inside the data fences.
        counts = [
            f"- {variant.key}: {variant.observations} observations, {variant.distinct_people} people"
            + (
                f", median session {variant.median_session_duration_s:.0f}s"
                if variant.median_session_duration_s is not None
                else ""
            )
            + (f", sampled at {variant.sampling_rate * 100:.3g}%" if variant.sampling_rate is not None else "")
            for variant in readout.variants
        ]
        sections = [
            f"Per-variant counts for this experiment scanner. {readout.unattributed_count} observations have no "
            "attributed variant.",
            as_untrusted_data("variant counts", counts),
        ]
        analysis = readout.analysis
        # The scout's records live on the parent project. The variants endpoint checks the caller's
        # parent access and credential scope with ScoutDataAccessPermission, and a tool sees
        # no credential, so a child environment gets its analysis only from the Variants tab.
        in_child_environment = self._team.parent_team_id is not None and self._team.parent_team_id != self._team.id
        if analysis is not None and in_child_environment:
            analysis = None
            sections.append(
                "This environment's variant analysis is on the scanner's Variants tab. Ask the user to open it there."
            )
        elif analysis is None:
            sections.append(
                "This scanner has no variant analysis scout, so there is no comparison of what users do. "
                "The user can set one up from the scanner's Scouts tab."
            )
        elif not analysis.current:
            sections.append(
                "Its variant analysis scout has no analysis of the scanner's current version yet. It runs on "
                "its schedule."
            )
        else:
            # A theme added after the tally started is counted over fewer summaries than the variant total.
            read_totals = {variant.key: variant.analysis_observations for variant in readout.variants}
            themes = [
                f"- {variant.key} ({variant.analysis_observations} summaries read): {line.theme}: "
                f"{line.statement} ({line.count} of {line.read if line.read is not None else variant.analysis_observations})"
                for variant in readout.variants
                for line in variant.digest or ()
            ]
            differences = [
                f"- {difference.theme}: {difference.statement} ("
                + ", ".join(
                    f"{key} {count} of {difference.read.get(key, read_totals.get(key))}"
                    for key, count in difference.counts.items()
                )
                + ")"
                for difference in readout.differences or ()
            ]
            sections.append(
                "The variant analysis scout's latest reading. Each count is out of the summaries it was counted over."
            )
            sections.append(as_untrusted_data("variant themes", themes or ["(no themes recorded)"]))
            sections.append(as_untrusted_data("differences", differences or ["(no differences recorded)"]))
        return "\n\n".join(sections), {
            "scanner_id": scanner_id,
            "variant_count": len(readout.variants),
            "has_analysis": analysis is not None and analysis.current,
        }


class SearchObservationsArgs(BaseModel):
    query: str = Field(
        max_length=2000,
        description="The natural-language search describing what to find in the recordings' reasoning.",
    )
    scanner_id: str | None = Field(
        default=None,
        description=(
            "Scope the search to a single scanner. When omitted, defaults to the scanner the user is viewing, "
            "or every scanner they can read when not on a scanner page."
        ),
    )
    verdict: list[str] | None = Field(
        default=None,
        description='Keep only monitor results with one of these verdicts (yes, no, inconclusive). e.g. ["yes"].',
    )
    tags: list[str] | None = Field(
        default=None,
        description='Keep only classifier results carrying any of these tags. e.g. ["abandoned"]. '
        "Matching is case/format-insensitive, so pass the tag as the user phrases it.",
    )
    min_score: float | None = Field(
        default=None, description="Keep only scorer results whose score is at least this value."
    )
    max_score: float | None = Field(
        default=None, description="Keep only scorer results whose score is at most this value."
    )
    date_from: str | None = Field(
        default=None,
        description="Only recordings analyzed at or after this time: ISO 8601, relative like '-7d', or 'now'.",
    )
    date_to: str | None = Field(
        default=None,
        description="Only recordings analyzed at or before this time: ISO 8601, relative like '-1d', or 'now'. "
        "Omit it to search through the current time.",
    )
    limit: int | None = Field(
        default=None,
        ge=1,
        le=MAX_SEARCH_LIMIT,
        description=f"Max number of matching recordings to return (default {DEFAULT_SEARCH_LIMIT}, capped at {MAX_SEARCH_LIMIT}).",
    )


@frozen
class _SearchScope:
    scanner_ids: list[str]
    label: str
    cross_scanner: bool
    limit: int


class SearchReplayVisionObservationsTool(ReplayVisionGatesMixin, MaxTool):
    # Reads and form-fills only; nothing here starts a scan.
    needs_confirmation: ClassVar[bool] = False
    name: str = "search_replay_vision_observations"
    description: str = SEARCH_OBSERVATIONS_TOOL_DESCRIPTION
    args_schema: type[BaseModel] = SearchObservationsArgs

    def get_required_resource_access(self) -> list[tuple[APIScopeObject, AccessControlLevel]]:
        # Observations expose recording-derived output, so reading them requires session_recording access.
        return [("session_recording", "viewer")]

    async def _arun_impl(
        self,
        query: str,
        scanner_id: str | None = None,
        verdict: list[str] | None = None,
        tags: list[str] | None = None,
        min_score: float | None = None,
        max_score: float | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int | None = None,
    ) -> tuple[str, dict[str, JsonValue]]:
        # Explicit argument wins; scene context is only the default scope when the model passed nothing.
        resolved_id = scanner_id or self.context.get("scanner_id")
        if not query or not query.strip():
            return "No search query provided. Please describe what to look for.", {"error": "empty_query"}

        try:
            filters = ObservationSearchFilters.from_raw(
                verdict, tags, min_score, max_score, date_from, date_to, timezone_info=self._team.timezone_info
            )
        except ValueError as e:
            return str(e), {"error": "invalid_date"}
        try:
            return await self._search(str(resolved_id) if resolved_id else None, query.strip(), filters, limit)
        except Exception as e:
            capture_exception(
                e,
                properties={"team_id": self._team.id, "user_id": self._user.id, "scanner_id": str(resolved_id)},
            )
            # Generic content — Max may relay it to the user, so don't surface the raw exception
            # (the full exception is captured to Sentry above).
            return "Something went wrong searching the observations. Please try again.", {"error": "search_failed"}

    async def _search(
        self, scanner_id: str | None, query: str, filters: ObservationSearchFilters, limit: int | None
    ) -> tuple[str, dict[str, JsonValue]]:
        # The embedding call is a 30s-bounded HTTP request; awaiting it lets the event loop schedule other work
        # instead of pinning a Django DB-pool thread for the full network RTT. The DB / ClickHouse pieces stay in
        # `database_sync_to_async` blocks on either side so each thread held is genuinely DB-bound.
        resolved_scope, short_circuit = await self._resolve_search_scope(scanner_id, limit)
        if short_circuit is not None:
            return short_circuit
        assert resolved_scope is not None  # narrows the union; either resolved_scope or short_circuit is non-None

        try:
            query_vector = await async_query_vector_for(self._team, query)
        except Exception:
            logger.warning("replay_vision.observation_search.embedding_failed", team_id=self._team.id, exc_info=True)
            # Could be a timeout, a transport error, or (commonly) the org not having opted into AI data processing.
            return (
                "Couldn't run the search — the embedding service didn't respond. If this persists, check that "
                "the organization has enabled AI data processing (Settings > AI).",
                {"error": "embedding_unavailable"},
            )

        return await self._rank_and_format(
            resolved_scope.scanner_ids,
            resolved_scope.label,
            resolved_scope.cross_scanner,
            resolved_scope.limit,
            query,
            query_vector,
            filters,
        )

    @database_sync_to_async
    def _resolve_search_scope(
        self, scanner_id: str | None, limit: int | None
    ) -> tuple[_SearchScope | None, tuple[str, dict[str, JsonValue]] | None]:
        """Sync gate + scope resolution — runs before the embedding HTTP call. Returns
        `(scope, None)` when search should proceed, or `(None, short_circuit)` when the caller should return
        the short-circuit (content, artifact) tuple as-is. Exactly one half is non-None."""
        # The embedding worker rejects opted-out orgs, but a cached query vector would skip that call.
        if not is_ai_data_processing_approved(self._team.id):
            return None, (
                "Searching Replay Vision observations needs AI data processing enabled for the organization "
                "(Settings > AI).",
                {"error": "ai_consent_required"},
            )
        scope = self._resolve_scanner_scope(scanner_id)
        if scope is None:
            # `not found` doubles as `no access` so we never leak a scanner's existence.
            return None, (f"Scanner {scanner_id} not found.", {"error": "not_found"})
        scanner_ids, scope_label, cross_scanner = scope
        if not scanner_ids:
            return None, (
                "No Replay Vision scanners are available to search.",
                {"error": "no_scanners", "result_count": 0},
            )

        # Clamp into [1, MAX] so a negative/zero/oversized limit can't reach the ClickHouse LIMIT clause.
        capped_limit = max(1, min(limit or DEFAULT_SEARCH_LIMIT, MAX_SEARCH_LIMIT))
        return _SearchScope(
            scanner_ids=scanner_ids, label=scope_label, cross_scanner=cross_scanner, limit=capped_limit
        ), None

    @database_sync_to_async
    def _rank_and_format(
        self,
        scanner_ids: list[str],
        scope_label: str,
        cross_scanner: bool,
        capped_limit: int,
        query: str,
        query_vector: list[float],
        filters: ObservationSearchFilters,
    ) -> tuple[str, dict[str, JsonValue]]:
        """Sync ClickHouse rank + ORM fetch + format — runs after the embedding HTTP call has resolved."""
        empty: tuple[str, dict[str, JsonValue]] = (
            f"No recordings from {scope_label} matched that search yet.",
            {"result_count": 0},
        )

        response = search_observations(
            self._team, self.user_access_control, scanner_ids, lambda: query_vector, capped_limit, filters
        )

        lines: list[str] = []
        matched_ids: list[str] = []
        for result in response.results:
            output = read_output(result.observation)
            if output is None:
                continue
            lines.append(format_line(result.observation, output, show_scanner=cross_scanner, show_ids=True))
            matched_ids.append(str(result.observation.id))

        if not lines:
            return empty

        header = (
            f'Recordings from {scope_label} most relevant to "{neutralize_markup(query)}" ({len(lines)} matches, '
            "best first). This is a ranked sample, not every matching recording and not one scan's results, "
            "so don't count rates or totals from it."
        )
        content = header + "\n\n" + as_untrusted_data("observations", lines)
        return content, {"result_count": len(lines), "observation_ids": matched_ids}

    def _resolve_scanner_scope(self, scanner_id: str | None) -> tuple[list[str], str, bool] | None:
        """Resolve the readable scanner ids for the search. Returns (scanner_ids, label, cross_scanner), or
        None when a specific scanner was requested but is missing/unreadable."""
        if scanner_id:
            scanner = _ToolAccess(self._team, self.user_access_control).scanner_for_reading(scanner_id)
            if scanner is None:
                return None
            # The scanner name is user-editable and the header sits outside the data fence, so keep it out of
            # tool output entirely (stored-injection guard); the searcher already knows which scanner they're on.
            return [str(scanner.id)], "the selected Replay Vision scanner", False
        # Experiment access included, and the experiment lookup batched into one query.
        readable = readable_observation_scanner_ids(self.user_access_control, self._team.id)
        return [str(sid) for sid in readable], "your Replay Vision scanners", True


# Everything a scan costs is priced per observation from this model unless a saved scanner names another.
DEFAULT_SCAN_MODEL = ScannerModel.GEMINI_3_FLASH_PREVIEW

# The scan tool takes no tags or scale, so it offers only the types a prompt alone configures.
_INLINE_SCAN_TYPES = {ScannerType.MONITOR, ScannerType.SUMMARIZER}

# A project can hold hundreds of scanners. The whole list lands in the model's context, so cap it and say so.
_MAX_LISTED = 50
# Free text from a model, so it gets a ceiling before it reaches a column.
MAX_FEEDBACK_LENGTH = 1000


def _dedup(session_ids: list[str]) -> list[str]:
    """Order-preserving; the same session twice in one batch would just be a wasted no-op."""
    return [s for s in dict.fromkeys(sid.strip() for sid in session_ids) if s]


def _truncate(text: str, limit: int = 120) -> str:
    collapsed = " ".join(text.split())
    return collapsed if len(collapsed) <= limit else collapsed[: limit - 1] + "\u2026"


def _credit_sentence(team: Team, cost: int, lead: str = "about") -> str:
    """Credits and dollars against what's left. One phrasing, so a conversation never prices the same
    number two different ways."""
    return _price(cost, quota_state(team.organization_id).remaining, lead)


def _price(cost: int, remaining: int | None, lead: str = "about") -> str:
    priced = f"{lead} {cost} credits (${cost / CREDITS_PER_DOLLAR:,.2f})"
    if remaining is None:
        return f"{priced}. This project has no monthly credit limit set."
    return f"{priced} of the {remaining} left this month."


def _spend_sentence(team: Team, model: str, count: int) -> str:
    """The credit sentence every confirmation prompt ends with.

    Spelled out in credits and dollars against what's left, because the whole point of the confirmation
    is that the user can see what the action costs before it happens.
    """
    return _credit_sentence(team, observation_credits_for_model(model) * count)


def _missing_recordings(team: Team, session_ids: list[str]) -> frozenset[str]:
    """Sessions with no recording inside retention. A scan of one can only end as `no_recording`.

    Fails open: the scan workflow applies the same gate, so a lookup error only loses the early answer.
    """
    try:
        found = session_replay_api.batch_session_exists(team, session_ids)
    except Exception:
        logger.warning("replay_vision.scan_tool.recording_lookup_failed", team_id=team.id, exc_info=True)
        return frozenset()
    return frozenset(session_id for session_id in session_ids if not found.get(session_id))


def _unanswered_line(observation: ReplayObservation) -> str:
    """One line for an observation that settled without an answer. Fenced by the caller: the message part of
    `error_reason` can carry provider text."""
    error_reason = parse_error_reason(observation.error_reason)
    message = error_reason.message
    detail = f": {plain_snippet(message, limit=200)}" if message.strip() else ""
    return (
        f"- (session {observation.session_id}) {observation.status} ({error_reason.raw_kind or 'unknown'}){detail} "
        f"[observation {observation.id}]"
    )


def _unanswered_reused(scanner: ReplayScanner, results: list[SessionScan]) -> list[ReplayObservation]:
    """Reused observations that settled as failed or ineligible. They count as `already_scanned`, but they
    hold no answer to reuse."""
    reused = [result.session_id for result in results if result.scan_outcome is ScanOutcome.ALREADY_SCANNED]
    if not reused:
        return []
    return list(
        ReplayObservation.objects.filter(
            team_id=scanner.team_id,
            scanner_id=scanner.id,
            session_id__in=reused,
            status__in=(ObservationStatus.FAILED, ObservationStatus.INELIGIBLE),
        ).only("id", "session_id", "status", "error_reason")
    )


def _billing_sync_pending(lead: str) -> tuple[str, dict[str, JsonValue]]:
    return (
        f"{lead}: this organization's billing details are still loading. Try again in a minute.",
        {"error": "billing_sync_pending"},
    )


def _no_recording_sentence(count: int) -> str:
    return (
        f"{count} recording(s) could not be found, so they were not scanned and cost nothing. A recording can "
        "be missing because it expired, was deleted, or has not finished ingesting. Check the session ids."
    )


def _scan_summary(
    started: int, results: list[SessionScan], missing_recordings: int, unanswered: list[ReplayObservation]
) -> str:
    counts = Counter(result.scan_outcome for result in results)
    parts = [f"Started {started} scan(s)."]
    if missing_recordings:
        parts.append(_no_recording_sentence(missing_recordings))
    answered = counts[ScanOutcome.ALREADY_SCANNED] - len(unanswered)
    if answered:
        parts.append(f"{answered} already had an answer, reused at no charge.")
    if unanswered:
        parts.append(
            f"{len(unanswered)} were scanned before and got no answer, so they were not scanned again. "
            "Tell the user why. retry_replay_vision_observation can scan a failed or ineligible one again."
        )
    if counts[ScanOutcome.ALREADY_RUNNING]:
        parts.append(f"{counts[ScanOutcome.ALREADY_RUNNING]} were already being scanned.")
    if counts[ScanOutcome.SKIPPED_QUOTA]:
        parts.append(f"{counts[ScanOutcome.SKIPPED_QUOTA]} were skipped: the monthly credit budget is used up.")
    if counts[ScanOutcome.SKIPPED_SCANNER_LIMIT]:
        parts.append(
            f"{counts[ScanOutcome.SKIPPED_SCANNER_LIMIT]} were skipped: this scanner reached its own credit limit. "
            "Scanning resumes when its billing period resets."
        )
    if counts[ScanOutcome.SKIPPED_LIMIT]:
        parts.append(f"{counts[ScanOutcome.SKIPPED_LIMIT]} were skipped: too many scans already running.")
    if counts[ScanOutcome.FAILED]:
        parts.append(f"{counts[ScanOutcome.FAILED]} failed to start.")
    if started:
        parts.append(
            "Each recording takes a few minutes. Results appear on the recordings when they finish. "
            "Read them, failures included, with get_replay_vision_scan_results."
        )
    summary = " ".join(parts)
    if unanswered:
        summary += "\n\n" + as_untrusted_data("observations", [_unanswered_line(o) for o in unanswered])
    return summary


SCAN_SESSIONS_TOOL_DESCRIPTION = """
Use this tool to have Replay Vision watch specific session recordings and answer a question about them.

# When to use
- The user has recordings in hand (from search_session_recordings, from context, or as explicit ids) and
  asks what happened in them, whether something occurred, or to classify or score them
- The user asks to run an existing scanner against particular sessions

# How it works
Each session is scanned by an LLM that watches the recording. Scanning costs credits from the project's
monthly Replay Vision budget, so the user is asked to confirm before anything starts.

Pass `prompt` for a one-off question: nothing is saved and nothing runs on a schedule. Pass `scanner_id`
instead to run a saved scanner over these sessions. Asking the same question twice reuses the answers it
already has rather than charging again.

# What it returns
Confirmation that scans started, and the scan id to read results through. Results are NOT immediate:
each recording takes minutes. Tell the user results will appear on the recordings, and use
get_replay_vision_scan_results with the scan id afterwards to read each recording's outcome, failures
included. Recordings that can't be found are reported up front and are not scanned.
"""


class ScanSessionsArgs(BaseModel):
    session_ids: list[str] = Field(
        description=(
            "Session recording ids to scan: the `session_id` values that filter_session_recordings or "
            "search_replay_vision_observations return. Ask the user rather than guessing if you don't have them. "
            "Don't substitute the recording open in the player for one the user asked about."
        )
    )
    prompt: str | None = Field(
        default=None,
        description=(
            "What to look for, in plain language, for a one-off question. Leave unset when passing "
            "scanner_id. Write it as a direct instruction grounded in what is observable in a recording."
        ),
    )
    scanner_id: str | None = Field(
        default=None,
        description="Run this saved scanner over the sessions instead of a one-off prompt.",
    )
    scanner_type: str = Field(
        default="monitor",
        description=(
            "For a one-off prompt: 'monitor' for an open-ended yes/no observation (the default), "
            "'summarizer' for a free-text summary. Ignored when scanner_id is set."
        ),
    )


class ScanReplayVisionSessionsTool(ReplayVisionGatesMixin, MaxTool):
    name: str = "scan_replay_vision_sessions"
    description: str = SCAN_SESSIONS_TOOL_DESCRIPTION
    args_schema: type[BaseModel] = ScanSessionsArgs

    def get_required_resource_access(self) -> list[tuple[APIScopeObject, AccessControlLevel]]:
        # Scanning mints or runs a scanner and spends credits, so it needs the same bar as creating one,
        # plus recording read because the output exposes recording contents.
        return [("replay_scanner", "editor"), ("session_recording", "viewer")]

    async def format_dangerous_operation_preview(
        self, session_ids: list[str], prompt: str | None = None, scanner_id: str | None = None, **kwargs
    ) -> str:
        return await self._preview(_dedup(session_ids), prompt, scanner_id)

    @database_sync_to_async
    def _preview(self, sessions: list[str], prompt: str | None, scanner_id: str | None) -> str:
        """One hop: the scanner lookup and the credit sentence share a connection."""
        model: str = DEFAULT_SCAN_MODEL
        what = f'the question "{_truncate(prompt or "")}"'
        if scanner_id:
            # The same gate the execution path applies. Without it, anyone who can use the tool could
            # pass a scanner id they can't read and see its name and cost in their own approval prompt.
            scanner = _ToolAccess(self._team, self.user_access_control).scanner_for(scanner_id)
            model = scanner.model if scanner else DEFAULT_SCAN_MODEL
            # The scanner name is user-editable, so it stays out of model-visible tool output; this
            # preview is rendered to the user who owns it, not fed back to the model.
            what = f"the saved scanner '{scanner.name}'" if scanner else f"the saved scanner (id {scanner_id})"
        # The scan refuses this many anyway, so the preview skips the unbounded recordings lookup.
        if len(sessions) > MAX_SESSIONS_PER_SCAN:
            return f"**Scan {len(sessions)} session(s)**: {MAX_SESSIONS_PER_SCAN} is the most one scan can take, so nothing will be scanned or charged."
        missing = len(_missing_recordings(self._team, sessions))
        to_scan = len(sessions) - missing
        if not to_scan:
            return f"**Scan {len(sessions)} session(s)**: none of these recordings can be found, so nothing will be scanned or charged."
        preview = (
            f"**Scan {to_scan} session(s)** with {what}. This spends {_spend_sentence(self._team, model, to_scan)}"
        )
        if missing:
            preview += f" {missing} more recording(s) can't be found and will be skipped."
        return preview

    async def _arun_impl(
        self,
        session_ids: list[str],
        prompt: str | None = None,
        scanner_id: str | None = None,
        scanner_type: str = "monitor",
    ) -> tuple[str, dict[str, JsonValue]]:
        sessions = _dedup(session_ids)
        if not sessions:
            return "No session ids to scan.", {"error": "no_sessions"}
        if len(sessions) > MAX_SESSIONS_PER_SCAN:
            return (
                f"That's {len(sessions)} recordings; {MAX_SESSIONS_PER_SCAN} is the most one scan can take. "
                "Narrow the selection and try again.",
                {"error": "too_many_sessions"},
            )
        if not await self._consent_given():
            return self._no_ai_consent()
        return await self._start_scan(sessions, prompt, scanner_id, scanner_type)

    @database_sync_to_async
    def _start_scan(
        self, sessions: list[str], prompt: str | None, scanner_id: str | None, scanner_type: str
    ) -> tuple[str, dict[str, JsonValue]]:
        scanner: ReplayScanner | None = None
        inline_config: dict[str, str] = {}
        inline_type = ScannerType.MONITOR
        if scanner_id:
            scanner = _ToolAccess(self._team, self.user_access_control).scanner_for(scanner_id)
            if scanner is None:
                return f"Scanner {scanner_id} not found.", {"error": "not_found"}
        else:
            if not prompt or not prompt.strip():
                return "Pass either a prompt or a scanner_id.", {"error": "no_prompt"}
            # Only the two types whose whole config is a prompt. A classifier or scorer would need tags or
            # a scale, which this tool's schema deliberately doesn't take, and would fail validation with a
            # message about a field the model was never offered.
            inline_type = ScannerType(scanner_type) if scanner_type in _INLINE_SCAN_TYPES else ScannerType.MONITOR
            inline_config = {"prompt": prompt.strip()}
            # Length and shape, through the validator the API uses. This config persists on the scanner and
            # is copied into every observation snapshot, so an unbounded prompt would live on both.
            message = scanner_config_error(inline_type, inline_config)
            if message is not None:
                return message, {"error": "invalid_config"}

        # Checked here, not left to the workflow: it marks a missing recording ineligible only after this
        # reply says the scan started.
        missing = _missing_recordings(self._team, sessions)
        missing_results = [{"session_id": s, "scan_outcome": "no_recording"} for s in sessions if s in missing]
        sessions = [s for s in sessions if s not in missing]
        if not sessions:
            return f"Nothing started. {_no_recording_sentence(len(missing_results))}", {
                "error": "no_recordings",
                "results": missing_results,
            }

        inline = None
        if scanner is None:
            inline = InlineScanSpec(scanner_type=inline_type, scanner_config=inline_config, model=DEFAULT_SCAN_MODEL)
        try:
            start = _start_sessions(self._team, self._user, sessions, scanner, inline)
        except BillingSyncPending:
            return _billing_sync_pending("Nothing started")
        scanner, scanned = start.scanner, start.outcomes
        results = [scan.as_stored() for scan in scanned] + missing_results
        if scanner is None:
            # No scanner is minted when nothing fits, which the in-flight cap causes as well as the quota.
            return _scan_summary(0, scanned, len(missing_results), []), {
                "error": "nothing_started",
                "results": results,
            }
        if any(result.scan_outcome is ScanOutcome.SKIPPED_SCANNER_LIMIT for result in scanned):
            record_scanner_limit_reached("max_tool")
        started = sum(result.scan_outcome is ScanOutcome.STARTED for result in scanned)
        summary = _scan_summary(started, scanned, len(missing_results), _unanswered_reused(scanner, scanned))
        return f"scan_id={start.scan_id}\n{summary}", {
            "scan_id": str(start.scan_id),
            "scanner_id": str(scanner.id),
            "results": results,
        }


def _start_sessions(
    team: Team, user: User, sessions: list[str], scanner: ReplayScanner | None, inline: InlineScanSpec | None
) -> "_ScanStart":
    if team.parent_team_id is not None:
        # Requests live under the main environment, so a child environment's scans are read by scanner.
        scanner, scanned = start_scans(team=team, user=user, session_ids=sessions, scanner=scanner, inline=inline)
        return _ScanStart.by_scanner(scanner, scanned)
    request, _ = create_observation_request(
        team=team,
        user=user,
        source=ObservationRequestSource.ASSISTANT,
        session_ids=sessions,
        scanner=scanner,
        inline=inline,
        idempotency_key=None,
        reference="",
    )
    scans = stored_scans(request)
    if any(scan.scan_outcome in OBSERVED_OUTCOMES for scan in scans):
        return _ScanStart(scanner=request.scanner, outcomes=scans, scan_id=str(request.id))
    # A request with nothing to read back would only keep the prompt and queue sweep work.
    request.delete()
    return _ScanStart.by_scanner(request.scanner, scans)


@frozen
class _ScanStart:
    scanner: ReplayScanner | None
    outcomes: list[SessionScan]
    # What the results tool reads the scans back by: a request id, or a scanner id when no request is kept.
    scan_id: str | None

    @classmethod
    def by_scanner(cls, scanner: ReplayScanner | None, outcomes: list[SessionScan]) -> "_ScanStart":
        return cls(scanner=scanner, outcomes=outcomes, scan_id=str(scanner.id) if scanner is not None else None)


SCAN_RESULTS_TOOL_DESCRIPTION = """
Use this tool to read what a Replay Vision scan found, one line per recording, failures included.

# When to use
- After scan_replay_vision_sessions, to read the answers once the recordings finish
- The user asks why a scan failed, why a recording shows an error, or whether a scan is done

# What it returns
Each recording's outcome for the scan: its answer, "still running", or why it could not be watched
(for example, no recording found or too short). Failed and ineligible lines carry an observation id
that retry_replay_vision_observation accepts. Reading this costs nothing.
"""


class ScanResultsArgs(BaseModel):
    scan_id: str = Field(description="The scan id that scan_replay_vision_sessions returned.")
    session_ids: list[str] | None = Field(
        default=None,
        description="Only report these recordings. Leave unset to report every recording in the scan.",
    )


class GetReplayVisionScanResultsTool(ReplayVisionGatesMixin, MaxTool):
    # Reads only; nothing here starts a scan.
    needs_confirmation: ClassVar[bool] = False
    name: str = "get_replay_vision_scan_results"
    description: str = SCAN_RESULTS_TOOL_DESCRIPTION
    args_schema: type[BaseModel] = ScanResultsArgs

    def get_required_resource_access(self) -> list[tuple[APIScopeObject, AccessControlLevel]]:
        return [("session_recording", "viewer")]

    async def _arun_impl(self, scan_id: str, session_ids: list[str] | None = None) -> tuple[str, dict[str, JsonValue]]:
        return await self._read(scan_id, _dedup(session_ids)[:MAX_SESSIONS_PER_SCAN] if session_ids else None)

    @database_sync_to_async
    def _read(self, scan_id: str, session_ids: list[str] | None) -> tuple[str, dict[str, JsonValue]]:
        request = _request_for(self._team, scan_id)
        if request is not None:
            return _read_request(self._team, self.user_access_control, request, session_ids)
        # Ids from child environments and older conversations name the scanner, not a request.
        scanner = _ToolAccess(self._team, self.user_access_control).scanner_for_reading(scan_id)
        if scanner is None:
            return f"Scan {scan_id} not found.", {"error": "not_found"}
        observations = ReplayObservation.objects.filter(team_id=self._team.id, scanner_id=scanner.id)
        if session_ids is not None:
            observations = observations.filter(session_id__in=session_ids)
        rows = list(
            accessible_observations(self.user_access_control, self._team.id, observations)
            .only("id", "session_id", "status", "error_reason", "scanner_result", "created_at", "session_started_at")
            .order_by("-created_at")[:MAX_SESSIONS_PER_SCAN]
        )
        lines = [_result_line(observation) for observation in rows]
        counts = Counter(str(observation.status) for observation in rows)
        return _results_reply(lines, counts, {o.session_id for o in rows}, session_ids)


def _request_for(team: Team, scan_id: str) -> ReplayObservationRequest | None:
    if team.parent_team_id is not None or not is_uuid(scan_id):
        return None
    # The tool only hands out its own requests, so an API or workflow request id reads as not found.
    return (
        ReplayObservationRequest.objects.for_team(team.id)
        .filter(id=scan_id, source=ObservationRequestSource.ASSISTANT)
        .first()
    )


def _read_request(
    team: Team, access: UserAccessControl, request: ReplayObservationRequest, session_ids: list[str] | None
) -> tuple[str, dict[str, JsonValue]]:
    # The tool never hands out a request without a scanner, so a null one means the scanner was deleted.
    if request.scanner_id is None or _ToolAccess(team, access).scanner_for_reading(str(request.scanner_id)) is None:
        return f"Scan {request.id} not found.", {"error": "not_found"}
    sessions = request_progress(request, session_ids=session_ids).sessions
    observed = [s.observation.id for s in sessions if s.observation is not None]
    readable = set(
        accessible_observations(
            access,
            team.id,
            ReplayObservation.objects.filter(team_id=team.id, id__in=observed),
        ).values_list("id", flat=True)
    )
    lines: list[str] = []
    counts: Counter[str] = Counter()
    reported: set[str] = set()
    for session in sessions:
        if session.observation is not None and session.observation.id not in readable:
            continue
        # A lost scan's row can still say running, and a skipped session's row is another request's scan.
        if session.observation is not None and session.state not in _REQUEST_VERDICT_STATES:
            lines.append(_result_line(session.observation))
            counts[str(session.observation.status)] += 1
        else:
            reason = f" ({session.scan_outcome})" if session.state == RequestSessionState.SKIPPED else ""
            lines.append(f"- (session {session.session_id}) {session.state.value}{reason}")
            counts[session.state.value] += 1
        reported.add(session.session_id)
    return _results_reply(lines, counts, reported, session_ids)


_REQUEST_VERDICT_STATES = frozenset({RequestSessionState.LOST, RequestSessionState.SKIPPED})


def _result_line(observation: ReplayObservation) -> str:
    if observation.status in (ObservationStatus.FAILED, ObservationStatus.INELIGIBLE):
        return _unanswered_line(observation)
    if observation.status == ObservationStatus.SUCCEEDED and (output := read_output(observation)):
        return format_line(observation, output, show_scanner=False)
    return f"- (session {observation.session_id}) {observation.status}"


def _results_reply(
    lines: list[str], counts: Counter[str], reported: set[str], session_ids: list[str] | None
) -> tuple[str, dict[str, JsonValue]]:
    not_scanned = [s for s in session_ids or [] if s not in reported]
    lines = lines + [f"- (session {s}) no scan on record" for s in not_scanned]
    if not lines:
        return "This scan has no recordings yet.", {"result_count": 0}
    header = [f"{count} {status}" for status, count in sorted(counts.items())]
    if not_scanned:
        header.append(f"{len(not_scanned)} not scanned")
    content = f"Scan results ({', '.join(header)}).\n\n" + as_untrusted_data("observations", lines)
    return content, {"result_count": sum(counts.values()), "status_counts": dict(counts)}


QUOTA_TOOL_DESCRIPTION = """
Use this tool to read the project's Replay Vision credit budget for the current billing month.

# When to use
- Before proposing a broad scanner or a large batch of scans, to check what the budget can absorb
- The user asks what Replay Vision has cost, how much budget is left, or why scans are being skipped

# What it returns
Credits used, credits remaining, the monthly limit, when the period resets, and the projected monthly
spend of the scanners already running. Reading this costs nothing.
"""


class ReplayVisionQuotaArgs(BaseModel):
    pass


class GetReplayVisionQuotaTool(ReplayVisionGatesMixin, MaxTool):
    # Reading the budget spends nothing.
    needs_confirmation: ClassVar[bool] = False
    name: str = "get_replay_vision_quota"
    description: str = QUOTA_TOOL_DESCRIPTION
    args_schema: type[BaseModel] = ReplayVisionQuotaArgs

    def get_required_resource_access(self) -> list[tuple[APIScopeObject, AccessControlLevel]]:
        return [("replay_scanner", "viewer")]

    async def _arun_impl(self) -> tuple[str, dict[str, JsonValue]]:
        return await self._read()

    @database_sync_to_async
    def _read(self) -> tuple[str, dict[str, JsonValue]]:
        snapshot = compute_quota_snapshot(self._team.organization_id)
        resets = snapshot.period_end.strftime("%b %-d")
        if snapshot.awaiting_billing_sync:
            content = "This organization's billing details are still loading, so its credits aren't known yet."
        elif snapshot.credit_limit is None:
            content = (
                f"{snapshot.credits_used} credits used this period, which resets on {resets}. "
                "This project has no monthly credit limit set."
            )
        else:
            content = (
                f"{snapshot.credits_used} of {snapshot.credit_limit} credits used, "
                f"{snapshot.remaining} left. The period resets on {resets}. "
                f"Scanners already running are projected to use {snapshot.projected_monthly_credits} a month."
            )
        return content, {
            "credits_used": snapshot.credits_used,
            "credit_limit": snapshot.credit_limit,
            "credits_remaining": snapshot.remaining,
            "projected_monthly_credits": snapshot.projected_monthly_credits,
            "period_end": snapshot.period_end.isoformat(),
        }


OBSERVATION_STATS_TOOL_DESCRIPTION = """
Use this tool to count a scanner's observations: the exact total and how it breaks down.

# When to use
- The user asks how many observations, scans or results a scanner has, or wants a summary of its usage
- You need a rate or a total. search_replay_vision_observations returns a capped sample and
  analyze_replay_vision_impact counts sessions in a time window, so neither can give one

# What it returns
Every observation the scanner has recorded, all time: the total, counts by status (succeeded, failed,
ineligible, still running), distinct sessions scanned, and the result breakdown over the succeeded ones
(verdict counts for a monitor, top tags for a classifier, score summary for a scorer). Reading this costs
nothing.
"""


class ObservationStatsArgs(BaseModel):
    scanner_id: str = Field(description="The scanner whose observations to count.")


class GetReplayVisionObservationStatsTool(ReplayVisionGatesMixin, MaxTool):
    # Reads only; nothing here starts a scan.
    needs_confirmation: ClassVar[bool] = False
    name: str = "get_replay_vision_observation_stats"
    description: str = OBSERVATION_STATS_TOOL_DESCRIPTION
    args_schema: type[BaseModel] = ObservationStatsArgs

    def get_required_resource_access(self) -> list[tuple[APIScopeObject, AccessControlLevel]]:
        return [("replay_scanner", "viewer"), ("session_recording", "viewer")]

    async def _arun_impl(self, scanner_id: str) -> tuple[str, dict[str, JsonValue]]:
        return await self._read(scanner_id)

    @database_sync_to_async
    def _read(self, scanner_id: str) -> tuple[str, dict[str, JsonValue]]:
        scanner = _ToolAccess(self._team, self.user_access_control).scanner_for_reading(scanner_id)
        if scanner is None:
            return f"Scanner {scanner_id} not found.", {"error": "not_found"}
        observations = accessible_observations(
            self.user_access_control,
            self._team.id,
            ReplayObservation.objects.filter(team_id=self._team.id, scanner_id=scanner.id),
        )
        stats = compute_observation_stats(scanner, observations)
        statuses, coverage = stats["status_counts"], stats["coverage"]
        content = (
            f"{statuses['total']} observation(s) in total: {statuses['succeeded']} succeeded, "
            f"{statuses['failed']} failed, {statuses['ineligible']} ineligible, {statuses['in_flight']} still "
            f"running. They cover {coverage['total_sessions']} distinct session(s)."
        )
        artifact: dict[str, Any] = {
            "total": statuses["total"],
            "status_counts": statuses,
            "total_sessions": coverage["total_sessions"],
        }
        if monitor := stats["monitor"]:
            artifact["monitor"] = monitor
            content += (
                f" Verdicts on the succeeded ones: {monitor['yes_total']} yes, {monitor['no_total']} no, "
                f"{monitor['inconclusive_total']} inconclusive."
            )
        elif classifier := stats["classifier"]:
            artifact["classifier"] = classifier
            tag_counts: Counter[str] = Counter()
            for row in classifier["fixed_ranked"] + classifier["freeform_ranked"]:
                tag_counts[row["tag"]] += row["count"]
            if tag_counts:
                ranked = sorted(tag_counts.items(), key=lambda item: (-item[1], item[0]))
                lines = [f"- {tag}: {count}" for tag, count in ranked]
                content += (
                    f" {classifier['total_with_tags']} succeeded observation(s) carry a tag. Top tags:\n\n"
                    + as_untrusted_data("tags", lines)
                )
        elif (scorer := stats["scorer"]) and (summary := scorer["summary"]):
            artifact["scorer"] = summary
            content += (
                f" Scores on the succeeded ones run from {summary['min']:g} to {summary['max']:g}, "
                f"median {summary['median']:g}, mean {summary['mean']:.2f}."
            )
        return content, artifact


RETRY_OBSERVATION_TOOL_DESCRIPTION = """
Use this tool to scan a recording again after its observation failed or came back ineligible.

# When to use
- The user asks to retry, re-run, or try again on an observation that failed

# What it does
Deletes the failed result and starts a fresh scan of the same recording with the same scanner. This
costs credits like any other scan, so the user is asked to confirm first. Only failed and ineligible
observations can be retried; a succeeded one already has its answer.
"""


def _observation_not_found(observation_id: str) -> tuple[str, dict[str, JsonValue]]:
    return (
        f"Observation {observation_id} not found. Pass an `observation_id`, not a recording's `session_id`.",
        {"error": "not_found"},
    )


class RetryObservationArgs(BaseModel):
    observation_id: str = Field(
        description=(
            "The `observation_id` of the failed or ineligible observation. A recording's `session_id` does not work here."
        )
    )


class RetryReplayVisionObservationTool(ReplayVisionGatesMixin, MaxTool):
    name: str = "retry_replay_vision_observation"
    description: str = RETRY_OBSERVATION_TOOL_DESCRIPTION
    args_schema: type[BaseModel] = RetryObservationArgs

    def get_required_resource_access(self) -> list[tuple[APIScopeObject, AccessControlLevel]]:
        return [("replay_scanner", "editor"), ("session_recording", "viewer")]

    async def format_dangerous_operation_preview(self, observation_id: str, **kwargs) -> str:
        return await self._preview(observation_id)

    @database_sync_to_async
    def _preview(self, observation_id: str) -> str:
        """One hop: the observation lookup and the credit sentence share a connection."""
        # Access-checked before anything is rendered: the preview would otherwise disclose the recording
        # id and cost of an observation whose scanner the caller can't read.
        observation = _ToolAccess(self._team, self.user_access_control).observation_for(observation_id)
        if observation is None:
            return f"Retry observation {observation_id}"
        spend = _spend_sentence(self._team, observation.scanner.model, 1)
        return f"**Scan recording {observation.session_id} again**, replacing the failed result. This spends {spend}"

    async def _arun_impl(self, observation_id: str) -> tuple[str, dict[str, JsonValue]]:
        if not await self._consent_given():
            return self._no_ai_consent()
        return await self._retry(observation_id)

    @database_sync_to_async
    def _retry(self, observation_id: str) -> tuple[str, dict[str, JsonValue]]:
        observation = _ToolAccess(self._team, self.user_access_control).observation_for(observation_id)
        if observation is None:
            return _observation_not_found(observation_id)
        try:
            outcome, _ = retry_observation(observation=observation, user=self._user)
        except BillingSyncPending:
            return _billing_sync_pending("Not retried")
        except QuotaLimitExceeded:
            return (
                "Not retried: this project's monthly Replay Vision credits are used up.",
                {"error": "quota_exhausted"},
            )
        except Throttled:
            return (
                "Not retried: too many scans are already running for this project. Try again in a few minutes.",
                {"error": "capped"},
            )
        if outcome is RetryOutcome.NOT_RETRYABLE:
            return (
                "Only failed or ineligible observations can be retried.",
                {"error": "not_retryable"},
            )
        if outcome is RetryOutcome.ALREADY_RUNNING:
            return (
                "The previous run for that recording is still finishing. Try again in a moment.",
                {"error": "already_running"},
            )
        if outcome is RetryOutcome.CAPPED:
            return (
                "Too many scans are already running for this project. Try again in a few minutes.",
                {"error": "capped"},
            )
        if outcome is not RetryOutcome.STARTED:
            return "Couldn't start the retry. Try again in a moment.", {"error": "start_failed"}
        return (
            f"Scanning recording {observation.session_id} again. It takes a few minutes.",
            {"session_id": observation.session_id, "scanner_id": str(observation.scanner_id)},
        )


def _first_error(errors: Any) -> str:
    """The first message out of a DRF error tree, for a chat that has no field to attach it to."""
    if isinstance(errors, dict):
        for value in errors.values():
            return _first_error(value)
    if isinstance(errors, list) and errors:
        return _first_error(errors[0])
    # Neutralized: a uniqueness message echoes a user-editable name straight back into model context.
    return neutralize_markup(str(errors))


class _UnwatchableExperimentError(Exception):
    """The caller named an experiment a scan cannot watch, so the create is refused rather than
    silently widened to every recording."""


def _scope_for(
    team: Team, access: UserAccessControl | None, experiment_id: int | None, variants: list[str] | None
) -> dict[str, Any] | None:
    """The `scope` for a scanner the caller asked to watch an experiment, or None for no experiment.

    The API refuses a new scope that names no variant, because an absent list would mean the wildcard
    the scope replaces. So naming none here resolves the experiment's own set, which is also what
    makes the list `all_at_creation`: only that is extended when the experiment gains a variant.

    `targetable_experiments` leaves object-level access to its caller, and resolving the set is what
    decides which refusal the serializer answers with, so a denied id must not reach it: the two
    messages would otherwise tell a caller whether an experiment they cannot read exists.
    """
    if experiment_id is None:
        return None
    scope: dict[str, Any] = {"kind": "experiment", "experiment_id": experiment_id}
    if not is_experiment_accessible(access, team.id, experiment_id):
        # Same answer as an id that does not exist, which is the serializer's own for a denied one.
        if variants:
            scope["variants"] = list(dict.fromkeys(variants))
            scope["variants_source"] = VariantsSource.USER.value
        return scope
    targetable = targetable_experiments(team, experiment_ids=[experiment_id])
    every = next((list(e.variants) for e in targetable if e.id == experiment_id), [])
    if variants:
        named = list(dict.fromkeys(variants))
        scope["variants"] = named
        # Naming every arm means the same as naming none, so it stores the same source and the
        # launch receiver extends both. The editor already reads a full set this way, and leaving
        # the two apart made the same request behave differently depending on where it came from.
        watches_every = bool(every) and not set(every) - set(named)
        scope["variants_source"] = VariantsSource.ALL_AT_CREATION.value if watches_every else VariantsSource.USER.value
        return scope
    if not every:
        # Never launched, group-aggregated, or no variants. Left to the serializer this draws its
        # variant refusal, and obeying that stores a subset the launch receiver never extends.
        raise _UnwatchableExperimentError
    scope["variants"] = every
    scope["variants_source"] = VariantsSource.ALL_AT_CREATION.value
    return scope


def _scanner_config_for(
    scanner_type: ScannerType,
    prompt: str,
    *,
    tags: list[str] | None,
    scale_min: float | None,
    scale_max: float | None,
    length: str | None,
    experiment_id: int | None = None,
    variants: list[str] | None = None,
) -> dict[str, Any]:
    """Assemble the per-type config from flat args.

    Flat rather than a nested object because the model fills these in one shot, and a missing piece
    should come back as the validator's own message ("Scale is required.") rather than a schema error.
    Type-specific keys are only included for their type, since the validator rejects unknown ones.
    """
    config: dict[str, Any] = {"prompt": prompt.strip()}
    if scanner_type == ScannerType.CLASSIFIER and tags is not None:
        config["tags"] = tags
    if scanner_type == ScannerType.SCORER and (scale_min is not None or scale_max is not None):
        config["scale"] = {"min": scale_min, "max": scale_max}
    if scanner_type in (ScannerType.SUMMARIZER, ScannerType.EXPERIMENT) and length is not None:
        config["length"] = length
    if scanner_type == ScannerType.EXPERIMENT:
        # Sent even when missing, so the validator answers with its own "Experiment is required."
        config["experiment_id"] = experiment_id
        if variants:
            config["variants"] = variants
    return config


def _estimate_is_fresh(scanner: ReplayScanner) -> bool:
    estimated_at = scanner.sweep_state.estimated_at
    return estimated_at is not None and timezone.now() - estimated_at < ESTIMATE_STALE_AFTER


def _scanner_facts(scanner: ReplayScanner) -> str:
    """The scanner fields the model needs to act on a scanner, without the user-editable name or prompt."""
    observations = scanner.sweep_state.estimated_monthly_observations
    if observations is None:
        estimate = "unknown (not estimated yet, call estimate_replay_vision_scanner)"
    elif not _estimate_is_fresh(scanner):
        estimate = f"{observations} (stale, call estimate_replay_vision_scanner)"
    else:
        estimate = str(observations)
    return (
        f"scanner_id={scanner.id} | type={scanner.scanner_type} | enabled={str(scanner.enabled).lower()} | "
        f"recordings={'filtered' if _has_recording_filter(scanner) else 'all'} | "
        f"sampling_rate={scanner.sampling_rate} | estimated_monthly_observations={estimate}"
    )


# The schedule owns time, and pinned session ids would turn a standing watch into a one-off scan.
_SCANNER_QUERY_IGNORED_KEYS = ("date_from", "date_to", "limit", "order", "order_direction", "session_ids")


def _scanner_query_for(recordings_filters: MaxRecordingUniversalFilters | None) -> dict[str, Any]:
    """The scanner `query` a recording filter stands for, in the shape the scanner form saves."""
    if recordings_filters is None:
        # Same default as the scanner form: real users only, unless the filter says otherwise.
        return {"kind": "RecordingsQuery", "filter_test_accounts": True}
    query = session_replay_api.recordings_query_from_filters(
        recordings_filters.model_dump(exclude_none=True)
    ).model_dump(mode="json", exclude_none=True)
    query = {key: value for key, value in query.items() if key not in _SCANNER_QUERY_IGNORED_KEYS}
    query.setdefault("filter_test_accounts", True)
    return query


def _has_recording_filter(scanner: ReplayScanner) -> bool:
    query = scanner.query if isinstance(scanner.query, dict) else {}
    return any(query.get(key) for key in SCANNER_QUERY_FILTER_KEYS) or experiment_id_of(scanner) is not None


_CREATE_SCANNER_TOOL_BODY = """
Use this tool to create a Replay Vision scanner: a standing watch that scans every future recording
matching a filter.

# When to use
- The user wants recordings that haven't happened yet to be scanned automatically
- The user asks to monitor, track, classify or score sessions on an ongoing basis

# When NOT to use
- The user has recordings in hand and a question about them. That's scan_replay_vision_sessions, which
  saves nothing and schedules nothing. Never create a scanner just to answer one question and delete it.

# Cost
An enabled scanner sweeps as often as every 5 minutes and spends credits on each matching recording, so it can drain
a monthly budget on its own. Creating one enabled asks the user to confirm, with the projected monthly
spend. Create it disabled (`enabled: false`) to set it up without spending anything yet.

Call get_replay_vision_quota first when proposing anything broad, and prefer a `sampling_rate` below 1.0
over an unfiltered scanner.

# Which recordings it scans
`recordings_filters` is the scanner's selection. Without it, the scanner scans every new recording in the
project at its `sampling_rate`. A recording search you ran earlier does not narrow the scanner: pass the
same filter here. Run filter_session_recordings with the filter first when you need to check that it
matches what the user means.

Put every exclusion in `recordings_filters`, for example `$device_type` to keep only mobile sessions. An
instruction in `prompt` to skip or label some recordings still scans them, and each one costs credits.

The estimate this tool returns covers the scanner's own selection. Quote that number, or call
estimate_replay_vision_scanner. Never extrapolate monthly cost from a sample of recordings you looked at.

# What it returns
The new scanner's id, whether it's running, its sampling rate, and its estimated monthly volume when one
is known. Use the id with update_replay_vision_scanner and estimate_replay_vision_scanner.

"""

_EXPERIMENTS_LEGACY = """# Experiments
To watch an A/B test, create an `experiment` scanner with the experiment's `experiment_id`. It scans only
the experiment's exposed sessions, records each session's variant from the exposure data, and samples the
variants evenly. Use compare_replay_vision_variants to read its results per variant. Don't scope another
scanner type to an experiment.
"""

_EXPERIMENTS_SCOPED = """# Experiments
To watch an A/B test, pass the experiment's `experiment_id` and pick the `scanner_type` that answers the
user's question, the same way you would without an experiment. The scanner then scans only the
experiment's exposed sessions, records each session's variant from the exposure data, and samples the
variants evenly. Use compare_replay_vision_variants to read its results per variant.
"""

CREATE_SCANNER_TOOL_DESCRIPTION = _CREATE_SCANNER_TOOL_BODY + _EXPERIMENTS_LEGACY
CREATE_SCANNER_TOOL_DESCRIPTION_SCOPED = _CREATE_SCANNER_TOOL_BODY + _EXPERIMENTS_SCOPED


class CreateScannerArgs(BaseModel):
    name: str = Field(description="Human-readable name, unique within the project.")
    prompt: str = Field(
        description=(
            "The instruction the model follows while watching one recording. Write it as a direct, "
            "specific question grounded in observable behavior, e.g. 'Did the user fail to complete "
            "checkout?'. Avoid vague adjectives and anything the model can't see in a recording. "
            "Don't use it to skip recordings: put exclusions in `recordings_filters`."
        )
    )
    scanner_type: str = Field(
        default="monitor",
        description=(
            "What each observation produces: 'monitor' for a yes/no answer with a reason, 'classifier' "
            "to assign tags from a fixed vocabulary, 'scorer' for a number on a scale, 'summarizer' for "
            "a free-text summary, 'experiment' for a summary of one A/B test's exposed sessions, with "
            "each session's variant."
        ),
    )
    tags: list[str] | None = Field(
        default=None,
        description=(
            "Classifiers only, and required for them: the fixed vocabulary the model picks from, e.g. "
            "['abandoned cart', 'payment error', 'browsing']. Cover the outcomes the user cares about "
            "and keep them distinguishable from each other."
        ),
    )
    scale_min: float | None = Field(
        default=None,
        description="Scorers only, and required for them: the low end of the scale, e.g. 0.",
    )
    scale_max: float | None = Field(
        default=None,
        description="Scorers only, and required for them: the high end of the scale, e.g. 5.",
    )
    length: str | None = Field(
        default=None,
        description="Summarizers and experiment scanners only, optional: 'short', 'medium' (the default) or 'long'.",
    )
    experiment_id: int | None = Field(
        default=None,
        description="Experiment scanners only, and required for them: the id of the experiment to watch.",
    )
    variants: list[str] | None = Field(
        default=None,
        description=(
            "Experiment scanners only, optional: the variant keys to watch. Leave it empty to watch every "
            "variant, which is what a comparison needs."
        ),
    )
    recordings_filters: MaxRecordingUniversalFilters | None = Field(
        default=None,
        description=(
            "Which recordings the scanner picks up, in the same shape as filter_session_recordings takes. "
            "Leave unset to scan every recording. Dates, ordering and session ids don't apply: the schedule "
            "controls time, so leave them out."
        ),
    )
    sampling_rate: float = Field(
        default=1.0,
        description="Fraction of matching recordings to scan, 0 to 1. Lower this to control spend.",
    )
    enabled: bool = Field(
        default=False,
        description=(
            "Leave false to create it without starting the sweep, which spends nothing. Set true only "
            "when the user has agreed to the recurring cost."
        ),
    )


class CreateScannerScopedArgs(CreateScannerArgs):
    """The create args with `vision-scanner-scope` on, where an experiment is a scope.

    The experiment no longer picks the answer format, so the retired `experiment` type is gone from
    `scanner_type` and `experiment_id` reads as something any format may carry.
    """

    scanner_type: str = Field(
        default="monitor",
        description=(
            "What each observation produces: 'monitor' for a yes/no answer with a reason, 'classifier' "
            "to assign tags from a fixed vocabulary, 'scorer' for a number on a scale, 'summarizer' for "
            "a free-text summary. Pass `experiment_id` alongside any of them to watch one A/B test."
        ),
    )
    length: str | None = Field(
        default=None,
        description="Summarizers only, optional: 'short', 'medium' (the default) or 'long'.",
    )
    experiment_id: int | None = Field(
        default=None,
        description="Optional: the id of an experiment to watch, which narrows the scan to its exposed sessions.",
    )
    variants: list[str] | None = Field(
        default=None,
        description=(
            "Only with `experiment_id`, optional: the variant keys to watch. Leave it empty to watch "
            "every variant, which is what a comparison needs."
        ),
    )


class CreateReplayVisionScannerTool(ReplayVisionGatesMixin, MaxTool):
    name: str = "create_replay_vision_scanner"
    description: str = CREATE_SCANNER_TOOL_DESCRIPTION
    args_schema: type[BaseModel] = CreateScannerArgs
    _scope_enabled: bool = False

    @classmethod
    async def create_tool_class(
        cls,
        *,
        team: Team,
        user: User,
        node_path: tuple[NodePath, ...] | None = None,
        state: AssistantState | None = None,
        config: RunnableConfig | None = None,
        context_manager: AssistantContextManager | None = None,
    ) -> Self:
        # The API refuses the experiment type under the flag, so the tool must not offer it.
        scoped = await database_sync_to_async(scope_api_enabled)(team, user)
        tool = cls(
            team=team,
            user=user,
            node_path=node_path,
            state=state,
            config=config,
            context_manager=context_manager,
            description=CREATE_SCANNER_TOOL_DESCRIPTION_SCOPED if scoped else CREATE_SCANNER_TOOL_DESCRIPTION,
            args_schema=CreateScannerScopedArgs if scoped else CreateScannerArgs,
        )
        tool._scope_enabled = scoped
        return tool

    def get_required_resource_access(self) -> list[tuple[APIScopeObject, AccessControlLevel]]:
        return [("replay_scanner", "editor"), ("session_recording", "viewer")]

    async def is_dangerous_operation(self, enabled: bool = False, **kwargs) -> bool:
        # Argument-dependent, so the mixin's `needs_confirmation` doesn't decide it: a disabled scanner has
        # no schedule and spends nothing, and only an enabled one needs a decision.
        return enabled is True

    async def format_dangerous_operation_preview(
        self,
        name: str = "",
        sampling_rate: float = 1.0,
        recordings_filters: MaxRecordingUniversalFilters | None = None,
        **kwargs,
    ) -> str:
        return await self._preview(
            name,
            sampling_rate,
            recordings_filters is not None,
            kwargs.get("experiment_id") if self._experiment_will_narrow(**kwargs) else None,
            kwargs.get("variants"),
        )

    def _experiment_will_narrow(self, **kwargs) -> bool:
        """Whether the scanner about to be saved really watches the named experiment.

        `_create` keeps the id only as a scope under the flag, or in the retired type's config
        without it, and drops it everywhere else. A preview read off the argument alone promised an
        experiment-only sweep for a create that scans the whole project.
        """
        if kwargs.get("experiment_id") is None:
            return False
        if self._scope_enabled:
            return True
        return kwargs.get("scanner_type") == ScannerType.EXPERIMENT

    def _watched_population(self, experiment_id: int, variants: list[str] | None) -> str:
        """The people a scoped scanner watches, told to the approver without naming the experiment.

        The approval prompt renders this preview and nothing else, so saying only "an experiment"
        made one variant and all of them read alike to the person approving the recurring spend.

        The experiment's name and its variant keys stay out. The stored preview is served to
        everyone who can open the conversation, and no access check can run per reader there, so
        it must say no more than the most restricted of them may read. That is the same line
        `scope_summary` draws, which withholds even the variant count from a denied caller.
        """
        # The same precedence `_scope_for` stores by, so the count matches the arms that get saved.
        if variants:
            # The caller's own list, so counting it concedes nothing they did not already send.
            watched = len(dict.fromkeys(variants))
        elif is_experiment_accessible(self.user_access_control, self._team.id, experiment_id):
            # `targetable_experiments` leaves object-level access to its caller, so resolving the
            # set for a denied id would hand them its arm count through the preview.
            targetable = targetable_experiments(self._team, experiment_ids=[experiment_id])
            experiment = next((e for e in targetable if e.id == experiment_id), None)
            watched = len(experiment.variants) if experiment else 0
        else:
            watched = 0
        if watched == 1:
            return "one variant's participants in an experiment"
        if watched > 1:
            return f"{watched} variants' participants in an experiment"
        return "an experiment's participants"

    @database_sync_to_async
    def _preview(
        self,
        name: str,
        sampling_rate: float,
        filtered: bool,
        experiment_id: int | None = None,
        variants: list[str] | None = None,
    ) -> str:
        spend = _spend_sentence(self._team, DEFAULT_SCAN_MODEL, 1)
        sampled = "" if sampling_rate >= 1.0 else f" It samples {sampling_rate:.0%} of them."
        # An experiment narrows the sweep as much as a filter does, so a preview that named only the
        # filter would ask the person to approve a far wider scan than the one about to be created.
        if experiment_id is not None:
            watched = self._watched_population(experiment_id, variants)
            scope = (
                f"every new recording of {watched} that matches its filter"
                if filtered
                else f"every new recording of {watched}"
            )
        else:
            scope = "every new recording that matches its filter" if filtered else "every new recording"
        return (
            f"**Create and enable** scanner '{name}'. It scans {scope} from now on, "
            f"sweeping as often as every 5 minutes.{sampled} Each recording costs {spend} "
            "Create it disabled instead if you want to size it first."
        )

    async def _arun_impl(
        self,
        name: str,
        prompt: str,
        scanner_type: str = "monitor",
        sampling_rate: float = 1.0,
        enabled: bool = False,
        tags: list[str] | None = None,
        scale_min: float | None = None,
        scale_max: float | None = None,
        length: str | None = None,
        experiment_id: int | None = None,
        variants: list[str] | None = None,
        recordings_filters: MaxRecordingUniversalFilters | None = None,
    ) -> tuple[str, dict[str, JsonValue]]:
        # Not gated on `enabled`: the serializer refuses to create either kind without consent, so
        # checking only for enabled ones turned the disabled path into an unhandled exception.
        if not await self._consent_given():
            return self._no_ai_consent()
        return await self._create(
            name,
            prompt,
            scanner_type,
            sampling_rate,
            enabled,
            tags,
            scale_min,
            scale_max,
            length,
            experiment_id,
            variants,
            recordings_filters,
        )

    @database_sync_to_async
    def _create(
        self,
        name: str,
        prompt: str,
        scanner_type: str,
        sampling_rate: float,
        enabled: bool,
        tags: list[str] | None,
        scale_min: float | None,
        scale_max: float | None,
        length: str | None,
        experiment_id: int | None,
        variants: list[str] | None,
        recordings_filters: MaxRecordingUniversalFilters | None,
    ) -> tuple[str, dict[str, JsonValue]]:
        if self._scope_enabled and variants and experiment_id is None:
            # Variants only mean something inside an experiment. Dropped silently, the scanner would
            # watch every recording instead of the arms the caller named, and spend against that.
            return "Name the experiment these variants belong to, or leave the variants out.", {
                "error": "variants_without_experiment"
            }
        resolved_type = scanner_type if scanner_type in VALID_SCANNER_TYPES else ScannerType.MONITOR
        # A request naming the refused type falls back to the format that answers in prose as it did.
        try:
            scope = (
                _scope_for(self._team, self.user_access_control, experiment_id, variants)
                if self._scope_enabled
                else None
            )
        except _UnwatchableExperimentError:
            return (
                "That experiment cannot be watched: it has to be launched, split people rather than "
                "groups, and have variants. Pick another one, or leave the experiment out.",
                {"error": "experiment_not_watchable"},
            )
        # On the flag, not on the scope: the type is refused with or without an experiment.
        if self._scope_enabled and resolved_type == ScannerType.EXPERIMENT:
            resolved_type = ScannerType.SUMMARIZER
        # Through the serializer, not ReplayScanner.objects.create: it owns the sampling-rate floor below
        # which a scanner silently never scans, the unique-name race, the estimate refresh, the built-in
        # featured digest, and the lifecycle event. A scanner Max makes should be the same object the UI makes.
        serializer = ReplayScannerSerializer(
            data={
                "name": name.strip(),
                "scanner_type": resolved_type,
                "scanner_config": _scanner_config_for(
                    ScannerType(resolved_type),
                    prompt,
                    tags=tags,
                    scale_min=scale_min,
                    scale_max=scale_max,
                    length=length,
                    experiment_id=None if scope is not None else experiment_id,
                    variants=None if scope is not None else variants,
                ),
                **({"scope": scope} if scope is not None else {}),
                "model": DEFAULT_SCAN_MODEL,
                "query": _scanner_query_for(recordings_filters),
                "sampling_rate": sampling_rate,
                "enabled": enabled,
            },
            # No HTTP request here, so the surface can't be derived from one. Declared instead, or
            # the creation-flow comparison counts a scanner Max made as one nobody can account for.
            context={
                "get_team": lambda: self._team,
                "user": self._user,
                "user_access_control": self.user_access_control,
                "event_source": EventSource.POSTHOG_AI,
            },
        )
        if not serializer.is_valid():
            return _first_error(serializer.errors), {"error": "invalid_config"}
        scanner = serializer.save()
        state = (
            "It's running and will scan new recordings as they arrive."
            if enabled
            else "It's turned off for now, so it isn't scanning or spending anything. Enable it when you're ready."
        )
        # The name stays out of `content`, which the model reads: it's user-editable from here on, and
        # the file's own rule keeps it outside the data fence. The artifact goes to the frontend.
        return (
            f"Created the {resolved_type} scanner. {state}\n{_scanner_facts(scanner)}\n"
            "Use this scanner_id with the other Replay Vision tools.",
            {
                "scanner_name": scanner.name,
                "scanner_id": str(scanner.id),
                "enabled": enabled,
            },
        )


def _monthly_spend_sentence(team: Team, scanner: ReplayScanner, sampling_rate: float) -> str:
    """Projected monthly cost of running a scanner, which is what enabling actually commits to.

    A per-recording price understates a schedule. The estimate is the same number the UI shows before
    saving; when it hasn't been computed yet, say so rather than imply a small one-off charge.
    """
    observations = scanner.sweep_state.estimated_monthly_observations
    if observations is None or not _estimate_is_fresh(scanner):
        return "Its monthly volume hasn't been estimated recently, so the cost isn't known up front."
    # The stored estimate is for the scanner's saved rate; rescale when the rate is changing.
    if scanner.sampling_rate:
        observations = round(observations * sampling_rate / scanner.sampling_rate)
    cost = observation_credits_for_model(scanner.model) * observations
    priced = _credit_sentence(team, cost, lead=f"about {observations} recordings a month,")
    return f"That's {priced}"


UPDATE_SCANNER_TOOL_DESCRIPTION = """
Use this tool to change a saved Replay Vision scanner: turn it on or off, rename it, reword its prompt,
change which recordings it picks up, or change how much of the matching traffic it samples.

# When to use
- The user wants to enable a scanner they created earlier, or pause one that's running
- The user wants to reword what a scanner looks for, or dial its sampling up or down
- The user wants a scanner to skip some recordings, or to cover more of them. Change `recordings_filters`,
  not the prompt: a recording the prompt tells the scanner to skip is still scanned and still costs credits.

# Cost
Enabling a scanner starts a sweep that runs as often as every 5 minutes and spends credits on each matching
recording, so enabling asks the user to confirm and shows the projected monthly spend. Raising the
sampling rate or changing the filter on a scanner that is already running does the same, because either
can widen what gets scanned.
Turning a scanner off, renaming it, or rewording its prompt spends nothing and doesn't ask.

Rewording the prompt does not rescan anything already observed; it applies to recordings scanned from
then on.
"""


class UpdateScannerArgs(BaseModel):
    scanner_id: str = Field(description="The scanner to change.")
    enabled: bool | None = Field(
        default=None,
        description="True to start its schedule, false to pause it. Leave unset to keep it as it is.",
    )
    name: str | None = Field(default=None, description="New name. Leave unset to keep the current one.")
    prompt: str | None = Field(
        default=None,
        description="New instruction for the scanner. Leave unset to keep the current one.",
    )
    sampling_rate: float | None = Field(
        default=None,
        description="New fraction of matching recordings to scan, 0 to 1. Leave unset to keep the current one.",
    )
    recordings_filters: MaxRecordingUniversalFilters | None = Field(
        default=None,
        description=(
            "Replaces which recordings the scanner picks up, in the same shape as filter_session_recordings "
            "takes. Leave unset to keep the current selection."
        ),
    )


class UpdateReplayVisionScannerTool(ReplayVisionGatesMixin, MaxTool):
    name: str = "update_replay_vision_scanner"
    description: str = UPDATE_SCANNER_TOOL_DESCRIPTION
    args_schema: type[BaseModel] = UpdateScannerArgs

    def get_required_resource_access(self) -> list[tuple[APIScopeObject, AccessControlLevel]]:
        return [("replay_scanner", "editor"), ("session_recording", "viewer")]

    async def is_dangerous_operation(
        self,
        scanner_id: str = "",
        enabled: bool | None = None,
        sampling_rate: float | None = None,
        recordings_filters: MaxRecordingUniversalFilters | None = None,
        **kwargs,
    ) -> bool:
        # Argument-dependent, so the mixin's `needs_confirmation` doesn't decide it. Only two edits commit
        # the project to spend: starting the schedule, and widening what a running schedule scans.
        # Pausing, renaming and rewording all cost nothing.
        return await self._starts_or_widens_spending(scanner_id, enabled, sampling_rate, recordings_filters is not None)

    @database_sync_to_async
    def _starts_or_widens_spending(
        self, scanner_id: str, enabled: bool | None, sampling_rate: float | None, refilters: bool
    ) -> bool:
        if enabled is True:
            return True
        scanner = _ToolAccess(self._team, self.user_access_control).scanner_for(scanner_id)
        if scanner is None or enabled is False or not scanner.enabled:
            return False
        # Whether a new filter matches more recordings isn't known until it's estimated, so it always asks.
        return refilters or (sampling_rate is not None and sampling_rate > scanner.sampling_rate)

    async def format_dangerous_operation_preview(
        self,
        scanner_id: str = "",
        enabled: bool | None = None,
        sampling_rate: float | None = None,
        recordings_filters: MaxRecordingUniversalFilters | None = None,
        **kwargs,
    ) -> str:
        return await self._preview(scanner_id, enabled, sampling_rate, recordings_filters is not None)

    @database_sync_to_async
    def _preview(self, scanner_id: str, enabled: bool | None, sampling_rate: float | None, refilters: bool) -> str:
        scanner = _ToolAccess(self._team, self.user_access_control).scanner_for(scanner_id)
        if scanner is None:
            return f"Update scanner {scanner_id}"
        rate = sampling_rate if sampling_rate is not None else scanner.sampling_rate
        if enabled is True:
            action = "**Turn on**"
        elif refilters:
            action = "**Change the filter on**"
        else:
            action = "**Widen**"
        spend = (
            "The new filter's monthly volume is estimated after saving, so its cost isn't known up front."
            if refilters
            else _monthly_spend_sentence(self._team, scanner, rate)
        )
        return (
            f"{action} scanner '{scanner.name}'. It sweeps as often as every 5 minutes, scanning "
            f"{rate:.0%} of matching recordings, and keeps spending until it's turned off. {spend}"
        )

    async def _arun_impl(
        self,
        scanner_id: str,
        enabled: bool | None = None,
        name: str | None = None,
        prompt: str | None = None,
        sampling_rate: float | None = None,
        recordings_filters: MaxRecordingUniversalFilters | None = None,
    ) -> tuple[str, dict[str, JsonValue]]:
        # The serializer refuses to enable without consent, so answer rather than raise.
        if enabled is True and not await self._consent_given():
            return self._no_ai_consent()
        return await self._update(scanner_id, enabled, name, prompt, sampling_rate, recordings_filters)

    @database_sync_to_async
    def _update(
        self,
        scanner_id: str,
        enabled: bool | None,
        name: str | None,
        prompt: str | None,
        sampling_rate: float | None,
        recordings_filters: MaxRecordingUniversalFilters | None,
    ) -> tuple[str, dict[str, JsonValue]]:
        scanner = _ToolAccess(self._team, self.user_access_control).scanner_for(scanner_id)
        if scanner is None:
            return f"Scanner {scanner_id} not found.", {"error": "not_found"}
        data: dict[str, Any] = {}
        if recordings_filters is not None:
            data["query"] = _scanner_query_for(recordings_filters)
        if enabled is not None:
            data["enabled"] = enabled
        if name is not None:
            data["name"] = name.strip()
        if sampling_rate is not None:
            data["sampling_rate"] = sampling_rate
        if prompt is not None:
            # Merged, not replaced: the rest of the config (tags, scale, length) belongs to its type.
            data["scanner_config"] = {**scanner.scanner_config, "prompt": prompt.strip()}
        if not data:
            return "Nothing to change. Say what you want to update.", {"error": "no_changes"}
        # Through the serializer so the sampling floor, the unique-name race, the estimate refresh on
        # enable and the version bump all hold, exactly as they do for a UI edit.
        serializer = ReplayScannerSerializer(
            scanner,
            data=data,
            partial=True,
            # No HTTP request here, so the serializer can't derive the access control from one; without
            # it the experiment-scope write guard would treat the caller as unrestricted.
            context={
                "get_team": lambda: self._team,
                "user": self._user,
                "user_access_control": self.user_access_control,
                "event_source": EventSource.POSTHOG_AI,
            },
        )
        if not serializer.is_valid():
            return _first_error(serializer.errors), {"error": "invalid_config"}
        updated = serializer.save()
        state = "It's running now." if updated.enabled else "It's turned off, so it isn't scanning or spending."
        return f"Updated the scanner. {state}\n{_scanner_facts(updated)}", {
            "scanner_id": str(updated.id),
            "enabled": updated.enabled,
            "changed": sorted(data),
        }


LIST_SCANNERS_TOOL_DESCRIPTION = """
Use this tool to see the Replay Vision scanners in the project, and to turn a scanner the user names
into the id every other Replay Vision tool needs.

# When to use
- The user refers to a scanner by name ("turn on my checkout scanner") and you don't have its id
- The user asks what scanners exist, which are running, or what they're each watching
- Before creating a scanner, to check whether one already covers the same question

# What it returns
Each scanner's id, name, type, whether it's running, its sampling rate, and its estimated monthly
volume where one has been computed. Reading this costs nothing.
"""


class ListScannersArgs(BaseModel):
    enabled_only: bool = Field(
        default=False,
        description="Only scanners currently running. Leave false to see paused ones too.",
    )


class ListReplayVisionScannersTool(ReplayVisionGatesMixin, MaxTool):
    # Reading the list spends nothing.
    needs_confirmation: ClassVar[bool] = False
    name: str = "list_replay_vision_scanners"
    description: str = LIST_SCANNERS_TOOL_DESCRIPTION
    args_schema: type[BaseModel] = ListScannersArgs

    def get_required_resource_access(self) -> list[tuple[APIScopeObject, AccessControlLevel]]:
        return [("replay_scanner", "viewer")]

    async def _arun_impl(self, enabled_only: bool = False) -> tuple[str, dict[str, JsonValue]]:
        return await self._list(enabled_only)

    @database_sync_to_async
    def _list(self, enabled_only: bool) -> tuple[str, dict[str, JsonValue]]:
        # Configured only, and RBAC-filtered like the scanner list endpoint: inline scans are throwaways
        # and a scanner the caller can't read shouldn't be nameable here.
        queryset = ReplayScanner.objects.filter(team_id=self._team.id).select_related("sweep_state")
        if enabled_only:
            queryset = queryset.filter(enabled=True)
        readable = self.user_access_control.filter_queryset_by_access_level(queryset).order_by("name", "id")
        listed = list(readable[:_MAX_LISTED])
        for listed_scanner in listed:
            load_sweep_state_or_default(listed_scanner)
        scanners = [
            {
                "scanner_id": str(s.id),
                # Names are user-editable, so they go back as untrusted data rather than as prose the
                # model reads as its own instruction.
                "name": neutralize_markup(s.name),
                "scanner_type": s.scanner_type,
                "enabled": s.enabled,
                "sampling_rate": s.sampling_rate,
                "estimated_monthly_observations": s.sweep_state.estimated_monthly_observations,
            }
            for s in listed
        ]
        if not scanners:
            return "This project has no Replay Vision scanners yet.", {"scanners": []}
        total = readable.count()
        running = sum(1 for s in scanners if s["enabled"])
        shown = f"{len(scanners)} of {total} scanner(s)" if total > len(scanners) else f"{len(scanners)} scanner(s)"
        # The name goes last and on one line, so an edited name can't forge another field or row.
        lines = [f"{_scanner_facts(s)} | name={' '.join(s.name.split())}" for s in listed]
        return (
            f"{shown}, {running} of those running. Use a scanner_id with the other Replay Vision tools.\n"
            + as_untrusted_data("scanners", lines, source="scanner settings that project members can edit"),
            {"scanners": scanners, "total": total},
        )


DELETE_SCANNER_TOOL_DESCRIPTION = """
Use this tool to delete a Replay Vision scanner.

# When to use
- The user explicitly asks to delete or remove a scanner

# What it does
Deletes the scanner and every observation it ever produced. That history is not recoverable, and the
usage already billed for those scans is not refunded. Pausing is almost always what someone wants
instead, so offer update_replay_vision_scanner with enabled false first, and only delete when the user
is clear that's what they mean. The user is asked to confirm, and the prompt says how many observations
will go with it.
"""


class DeleteScannerArgs(BaseModel):
    scanner_id: str = Field(description="The scanner to delete, along with all of its observations.")


class DeleteReplayVisionScannerTool(ReplayVisionGatesMixin, MaxTool):
    # Spends nothing, but destroys history irreversibly, which is its own reason to ask.
    needs_confirmation: ClassVar[bool] = True
    name: str = "delete_replay_vision_scanner"
    description: str = DELETE_SCANNER_TOOL_DESCRIPTION
    args_schema: type[BaseModel] = DeleteScannerArgs

    def get_required_resource_access(self) -> list[tuple[APIScopeObject, AccessControlLevel]]:
        return [("replay_scanner", "editor")]

    async def format_dangerous_operation_preview(self, scanner_id: str = "", **kwargs) -> str:
        return await self._preview(scanner_id)

    @database_sync_to_async
    def _preview(self, scanner_id: str) -> str:
        scanner = _ToolAccess(self._team, self.user_access_control).scanner_for(scanner_id)
        if scanner is None:
            return f"Delete scanner {scanner_id}"
        observations = ReplayObservation.objects.filter(team_id=self._team.id, scanner_id=scanner.id).count()
        return (
            f"**Delete** scanner '{scanner.name}' and its {observations} observation(s). The results are "
            "gone for good and the credits already spent on them aren't refunded. Pausing it instead "
            "keeps the history."
        )

    async def _arun_impl(self, scanner_id: str) -> tuple[str, dict[str, JsonValue]]:
        return await self._delete(scanner_id)

    @database_sync_to_async
    def _delete(self, scanner_id: str) -> tuple[str, dict[str, JsonValue]]:
        scanner = _ToolAccess(self._team, self.user_access_control).scanner_for(scanner_id)
        if scanner is None:
            return f"Scanner {scanner_id} not found.", {"error": "not_found"}
        name, deleted_id = scanner.name, str(scanner.id)
        report_user_action(
            self._user,
            SCANNER_DELETED_EVENT,
            delete_scanner(scanner),
            team=self._team,
            analytics_props={"source": EventSource.POSTHOG_AI},
        )
        return "Deleted the scanner and its observations.", {"scanner_id": deleted_id, "name": name}


ESTIMATE_SCANNER_TOOL_DESCRIPTION = """
Use this tool to find out how many recordings a scanner would scan each month, and what that would
cost, before enabling it.

# When to use
- After creating a scanner disabled, so the user sees its monthly spend before it starts
- Before enabling a scanner the user created earlier
- The user asks how expensive a scanner would be, or how much traffic it would cover

# What it returns
Projected recordings a month, what that costs in credits, and what's left in the monthly budget. The
projection counts every recording the scanner's own filter matches. Estimating costs nothing and scans
nothing.

This is the only source for a scanner's monthly cost. Never work one out from a recording search or a
sample of observations: neither covers the scanner's full selection.

Pass `scanner_id` to size a scanner that already exists. A scanner that doesn't exist yet can't be
sized, so create it disabled first. Pass `sampling_rate` on its own to see what a different rate would cost.
"""


class EstimateScannerArgs(BaseModel):
    scanner_id: str = Field(description="The scanner to size.")
    sampling_rate: float | None = Field(
        default=None,
        description="Try a different fraction of matching recordings, 0 to 1. Leave unset to use the scanner's own.",
    )


class EstimateReplayVisionScannerTool(ReplayVisionGatesMixin, MaxTool):
    # Counts candidate sessions; scans nothing.
    needs_confirmation: ClassVar[bool] = False
    name: str = "estimate_replay_vision_scanner"
    description: str = ESTIMATE_SCANNER_TOOL_DESCRIPTION
    args_schema: type[BaseModel] = EstimateScannerArgs

    def get_required_resource_access(self) -> list[tuple[APIScopeObject, AccessControlLevel]]:
        # The candidate query runs over recording data, so a probed filter could leak recording metadata.
        return [("replay_scanner", "viewer"), ("session_recording", "viewer")]

    async def _arun_impl(self, scanner_id: str, sampling_rate: float | None = None) -> tuple[str, dict[str, JsonValue]]:
        return await self._estimate(scanner_id, sampling_rate)

    @database_sync_to_async
    def _estimate(self, scanner_id: str, sampling_rate: float | None) -> tuple[str, dict[str, JsonValue]]:
        scanner = _ToolAccess(self._team, self.user_access_control).scanner_for(scanner_id, "viewer")
        if scanner is None:
            return f"Scanner {scanner_id} not found.", {"error": "not_found"}
        rate = scanner.sampling_rate if sampling_rate is None else sampling_rate
        if not 0.0 <= rate <= 1.0:
            return "Sampling rate has to be between 0 and 1.", {"error": "invalid_sampling_rate"}
        observations = _cached_projection(scanner, rate)
        if observations is None:
            try:
                estimate = estimate_scanner_session_volume(
                    team=self._team,
                    query=scanner.targeted_recordings_query(),
                    # The exposure filter's access check runs as whoever is asking Max.
                    user=self._user,
                    ch_user=ClickHouseUser.REPLAY_VISION,
                    budget=PREVIEW_ESTIMATE_BUDGET,
                )
            except Exception:
                logger.exception("replay_vision.max_tools.estimate_failed", scanner_id=scanner_id)
                return "Couldn't work out the volume for that scanner just now.", {"error": "estimate_failed"}
            observations = project_monthly_observations(estimate, rate)
        cost = observation_credits_for_model(scanner.model) * observations
        remaining = quota_state(self._team.organization_id).remaining
        return (
            f"About {observations} recordings a month at {rate:.0%} sampling, costing roughly "
            f"{_price(cost, remaining, lead='')}".strip(),
            {
                "estimated_monthly_observations": observations,
                "estimated_monthly_credits": cost,
                "sampling_rate": rate,
                "credits_remaining": remaining,
            },
        )


def _cached_projection(scanner: ReplayScanner, rate: float) -> int | None:
    """The stored estimate, when it's still good for this scanner.

    `ReplayScanner.save` clears `estimated_at` whenever a volume input changes, so a fresh timestamp
    means the number still matches the config. Rescaling by rate keeps a model iterating on sampling
    off ClickHouse entirely, which is the common case for this tool.
    """
    observations = scanner.sweep_state.estimated_monthly_observations
    if observations is None or not _estimate_is_fresh(scanner):
        return None
    if not scanner.sampling_rate:
        return None
    return round(observations * rate / scanner.sampling_rate)


LABEL_OBSERVATION_TOOL_DESCRIPTION = """
Use this tool to record whether a Replay Vision scanner got a recording right.

# When to use
- The user says a particular result was wrong, or was a good catch
- You've shown a user an observation and they've told you whether they agree with it

# What it does
Saves the team's shared verdict on that observation, with optional written context. It's how a scanner's
accuracy gets tracked, and it feeds prompt improvements later. It costs nothing and doesn't rescan.
"""


class LabelObservationArgs(BaseModel):
    observation_id: str = Field(
        description=(
            "The `observation_id` of the observation the user is judging, from search_replay_vision_observations. "
            "A recording's `session_id` does not work here."
        )
    )
    is_correct: bool = Field(description="True if the scanner got this recording right, false if it didn't.")
    feedback: str | None = Field(
        max_length=MAX_FEEDBACK_LENGTH,
        default=None,
        description="Optional note on what it got right or wrong, or what it should have concluded.",
    )


class LabelReplayVisionObservationTool(ReplayVisionGatesMixin, MaxTool):
    # A rating; nothing is scanned.
    needs_confirmation: ClassVar[bool] = False
    name: str = "label_replay_vision_observation"
    description: str = LABEL_OBSERVATION_TOOL_DESCRIPTION
    args_schema: type[BaseModel] = LabelObservationArgs

    def get_required_resource_access(self) -> list[tuple[APIScopeObject, AccessControlLevel]]:
        return [("replay_scanner", "editor"), ("session_recording", "viewer")]

    async def _arun_impl(
        self, observation_id: str, is_correct: bool, feedback: str | None = None
    ) -> tuple[str, dict[str, JsonValue]]:
        return await self._label(observation_id, is_correct, feedback)

    @database_sync_to_async
    def _label(self, observation_id: str, is_correct: bool, feedback: str | None) -> tuple[str, dict[str, JsonValue]]:
        observation = _ToolAccess(self._team, self.user_access_control).observation_for(observation_id)
        if observation is None:
            return _observation_not_found(observation_id)
        cleaned_feedback = (feedback or "").strip()[:MAX_FEEDBACK_LENGTH]
        rating = rate_observation(
            observation=observation, user=self._user, is_correct=is_correct, feedback=cleaned_feedback
        )
        if rating.changed:
            report_user_action(
                self._user,
                RATED_EVENT,
                rating.event_properties,
                team=self._team,
                analytics_props={"source": EventSource.POSTHOG_AI},
            )
        verdict = "correct" if is_correct else "wrong"
        return f"Recorded that the scanner was {verdict} on that recording.", {
            "observation_id": observation_id,
            "is_correct": is_correct,
        }


IMPACT_TOOL_DESCRIPTION = """
Use this tool to find out how many sessions and people a scanner's findings affected, and optionally to
put those people into a cohort.

# When to use
- The user asks how widespread something is: how many users hit the bug the scanner found
- The user wants to act on the affected people, e.g. target them in a survey or exclude them from an
  experiment

# What it counts
Distinct sessions and people, not observations, from successful scans of sessions that started inside
the window. It is not a scanner's total: for how many observations a scanner has, or its breakdown by
status, verdict, tag or score, use get_replay_vision_observation_stats.

# Narrowing
A monitor counts its `yes` verdicts unless you pass `verdict`. A classifier needs `tag`, and a scorer
needs `min_score` and/or `max_score`.

# The cohort
Set `create_cohort` to true only when the user has asked for one. It writes a static, dated cohort of
the affected people that does not update itself; asking again makes another one. Counting costs nothing
and scans nothing.
"""


class ImpactArgs(BaseModel):
    scanner_id: str = Field(description="The scanner whose findings to measure.")
    window_days: int = Field(default=30, ge=1, le=365, description="How many days back to count over, 1 to 365.")
    verdict: ObservationVerdict | None = Field(
        default=None, description="Monitors only: count this verdict (yes, no, inconclusive). Defaults to yes."
    )
    tag: str | None = Field(default=None, description="Classifiers only: count just this tag.")
    min_score: float | None = Field(default=None, description="Scorers only: count scores at or above this.")
    max_score: float | None = Field(default=None, description="Scorers only: count scores at or below this.")
    create_cohort: bool = Field(
        default=False,
        description="Also create a static cohort of the affected people. Only when the user asked for one.",
    )


class AnalyzeReplayVisionImpactTool(ReplayVisionGatesMixin, MaxTool):
    # Counts existing observations; scans nothing.
    name: str = "analyze_replay_vision_impact"
    description: str = IMPACT_TOOL_DESCRIPTION
    args_schema: type[BaseModel] = ImpactArgs

    def get_required_resource_access(self) -> list[tuple[APIScopeObject, AccessControlLevel]]:
        return [("replay_scanner", "viewer"), ("session_recording", "viewer")]

    async def is_dangerous_operation(self, create_cohort: bool = False, **kwargs) -> bool:
        # Counting is free. Writing a cohort is a lasting artifact in the project, so only that branch asks.
        return create_cohort

    async def format_dangerous_operation_preview(self, **kwargs) -> str:
        return "**Create a cohort** of the people this scanner flagged. It's a static, dated snapshot."

    async def _arun_impl(
        self,
        scanner_id: str,
        window_days: int = 30,
        verdict: str | None = None,
        tag: str | None = None,
        min_score: float | None = None,
        max_score: float | None = None,
        create_cohort: bool = False,
    ) -> tuple[str, dict[str, JsonValue]]:
        return await self._analyze(scanner_id, window_days, verdict, tag, min_score, max_score, create_cohort)

    @database_sync_to_async
    def _analyze(
        self,
        scanner_id: str,
        window_days: int,
        verdict: str | None,
        tag: str | None,
        min_score: float | None,
        max_score: float | None,
        create_cohort: bool,
    ) -> tuple[str, dict[str, JsonValue]]:
        # Cohort creation writes, so it needs editor; counting alone needs only viewer.
        scanner = _ToolAccess(self._team, self.user_access_control).scanner_for(
            scanner_id, "editor" if create_cohort else "viewer"
        )
        if scanner is None or not can_read_targeted_experiment(self.user_access_control, self._team.id, scanner):
            return f"Scanner {scanner_id} not found.", {"error": "not_found"}
        # Row-level too: a retargeted scanner keeps observations from experiments the user can't view.
        readable = accessible_observations(self.user_access_control, self._team.id, ReplayObservation.objects.all())
        # Raises on filter/scanner-type mismatches the description invites Max to try, and the messages
        # are written for a person, so hand them back instead of crashing the turn.
        try:
            verdict_choice = ObservationVerdict(verdict) if verdict is not None else None
            impact = compute_scanner_impact(
                scanner,
                window_days,
                verdict=verdict_choice,
                tag=tag,
                min_score=min_score,
                max_score=max_score,
                observations=readable,
            )
        except ValueError as exc:
            return str(exc), {"error": "invalid_filters"}
        artifact: dict[str, Any] = {
            "affected_sessions": impact.affected_sessions,
            "affected_users": impact.affected_users,
            "sessions_without_user": impact.sessions_without_user,
            "window_days": window_days,
        }
        content = (
            f"{impact.affected_sessions} session(s) and {impact.affected_users} identified person(s) over the "
            f"last {window_days} days. {impact.sessions_without_user} session(s) had no identified person."
        )
        if not create_cohort:
            return content, artifact
        # The tool's declared access covers reading the scanner, not writing a cohort. The API checks
        # this separately for the same reason: cohort access isn't implied by the scanner's.
        if not self.user_access_control.check_access_level_for_resource("cohort", required_level="editor"):
            return f"{content} Saving them as a cohort needs cohort edit access.", artifact
        try:
            cohort, members = create_affected_cohort(
                scanner,
                self._user,
                window_days,
                verdict=verdict_choice,
                tag=tag,
                min_score=min_score,
                max_score=max_score,
                observations=readable,
            )
        except ValueError as exc:
            return f"{content} Couldn't build a cohort: {exc}", artifact
        artifact |= {"cohort_id": cohort.id, "cohort_members": members}
        return (
            f"{content} Put {members} of them into a static cohort, which doesn't update itself.",
            artifact,
        )
