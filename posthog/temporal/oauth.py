from collections.abc import Collection, Mapping
from datetime import timedelta
from typing import Any, Literal, TypedDict, cast
from uuid import UUID

from django.conf import settings

import structlog

from posthog.llm.wizard_blocklist import WIZARD_BLOCKED_DETAIL
from posthog.models import OAuthApplication
from posthog.models.oauth import mint_oauth_access_token
from posthog.models.team.team import Team
from posthog.scopes.catalog import (
    MCP_BUILT_IN_AGENT_SCOPE,
    SCOUT_MONITORING_RESULT_SCOPE,
    SLACK_RUN_SCOPE,
    translate_renamed_scopes,
)
from posthog.scopes.ceilings import resolve_ceiling
from posthog.scopes.exposure import GRANTABLE_API_SCOPE_OBJECTS, OAUTH_SCOPES_HIDDEN
from posthog.utils import get_instance_region

from products.security.backend.facade.api import access_refused as security_access_refused
from products.security.backend.facade.contracts import SubjectInput as SecuritySubject
from products.security.backend.facade.enums import Surface as SecuritySurface

logger = structlog.get_logger(__name__)

ARRAY_APP_CLIENT_ID_US = "HCWoE0aRFMYxIxFNTTwkOORn5LBjOt2GVDzwSw5W"
ARRAY_APP_CLIENT_ID_EU = "AIvijgMS0dxKEmr5z6odvRd8Pkh5vts3nPTzgzU9"
ARRAY_APP_CLIENT_ID_DEV = "DC5uRLVbGI02YQ82grxgnK6Qn12SXWpCqdPb60oZ"
POSTHOG_DESKTOP_MOBILE_APP_CLIENT_ID_US = "a5TY7w9IjFYfes6dkPgZe6envclWw3bm2UD8ZTlm"
POSTHOG_DESKTOP_MOBILE_APP_CLIENT_ID_EU = "1A7vO138Fh5sYmJislicN4F5HnttI6urmFttxPDU"
POSTHOG_AI_APP_CLIENT_ID_US = "N6UgOECSl98ag1xajxPphGApQXYEVvJIwzCXotKu"
POSTHOG_AI_APP_CLIENT_ID_EU = "0Lizwa3mFSlBuEEQ8V8FMJlskUXpDuSmoEdhzxyi"
POSTHOG_AI_APP_CLIENT_ID_DEV = "DD2ZLG6a2YEUtpPANSzSiIBPuUryYmbndLnKKUy1"
SIGNALS_APP_CLIENT_ID_US = "jpSRPhGBBbDGpKprit9bgJEuo6oUTa8ULymqf8PE"
SIGNALS_APP_CLIENT_ID_EU = "nqZsiFEbu1fCWDK3r8QtSGwKmmANxVIgfZmTXywk"
SIGNALS_APP_CLIENT_ID_DEV = "xMT3Nejjbi4lUdhJLkzmCVJKFsx0JsHXdU0pIjl8"

ARRAY_APP_ID_DEV = "019ebb47-c750-0000-e1ea-723a6ff112d3"
POSTHOG_AI_APP_ID_DEV = "019edb1a-cce4-0000-1f6d-682061862da9"
SIGNALS_APP_ID_DEV = "019fb2ee-9d54-0000-61d9-faf825230d44"

POSTHOG_DESKTOP_OAUTH_CLIENT_IDS = frozenset(
    {
        ARRAY_APP_CLIENT_ID_US,
        ARRAY_APP_CLIENT_ID_EU,
        ARRAY_APP_CLIENT_ID_DEV,
        POSTHOG_DESKTOP_MOBILE_APP_CLIENT_ID_US,
        POSTHOG_DESKTOP_MOBILE_APP_CLIENT_ID_EU,
    }
)

# OAuth applications used to mint sandbox agent tokens. The Array applications also
# issue interactive Desktop grants, so membership in this set does not prove sandbox origin.
POSTHOG_CODE_OAUTH_APP_CLIENT_IDS = frozenset({ARRAY_APP_CLIENT_ID_US, ARRAY_APP_CLIENT_ID_EU, ARRAY_APP_CLIENT_ID_DEV})

# The dedicated "Signals" OAuth app, minted for every Signals sandbox run (scouts and
# report-driven tasks alike). Held apart from the Array app so the LLM gateway can pin the
# `signals` product to it: while the two share an app, a Signals token also satisfies every
# other product that app is authorized for, and the product a caller declares is a path
# segment it chooses, so a per-product budget on a shared app is advisory rather than binding.
SIGNALS_OAUTH_APP_CLIENT_IDS = frozenset(
    {
        SIGNALS_APP_CLIENT_ID_US,
        SIGNALS_APP_CLIENT_ID_EU,
        SIGNALS_APP_CLIENT_ID_DEV,
    }
)

SANDBOX_OAUTH_APP_CLIENT_IDS = frozenset(
    {
        *POSTHOG_CODE_OAUTH_APP_CLIENT_IDS,
        POSTHOG_AI_APP_CLIENT_ID_US,
        POSTHOG_AI_APP_CLIENT_ID_EU,
        POSTHOG_AI_APP_CLIENT_ID_DEV,
        *SIGNALS_OAUTH_APP_CLIENT_IDS,
    }
)

# The dedicated "PostHog AI" OAuth app. Tokens minted against it are only ever created
# server-side for PostHog AI sandbox agents, so a request bearing one is authoritatively
# attributable to PostHog AI regardless of spoofable user-agent or client headers.
POSTHOG_AI_OAUTH_APP_CLIENT_IDS = frozenset(
    {
        POSTHOG_AI_APP_CLIENT_ID_US,
        POSTHOG_AI_APP_CLIENT_ID_EU,
        POSTHOG_AI_APP_CLIENT_ID_DEV,
    }
)

# The WebMCP proxy mints its tokens server-side against this CIMD application, so a request
# bearing one is attributable to WebMCP for the same reason as above. The CIMD document lives in
# the posthog.com repo, so one client_id serves every region.
WEBMCP_APP_CLIENT_ID = "https://posthog.com/.well-known/oauth/webmcp/client-metadata.json"

McpScopePreset = Literal[
    "read_only",
    "full",
    "signals_scout",
    "signals_scout_reports",
    "signals_scout_experiment",
    "signals_research",
    "signals_assessment",
    "signals_implementation",
]
SandboxOAuthApplication = Literal["array", "posthog_ai", "signals"]

# Granted only to sandbox runs a person started by hand (see `interactive_run` in
# posthog/scopes/exposure.py). Kept out of `INTERNAL_SCOPES` so a scheduled run never carries it.
INTERACTIVE_RUN_SCOPE = "interactive_run:read"


INTERNAL_SCOPES: list[str] = [
    "task:write",
    # Inbox endpoints move from `task:*` to `inbox:*` scopes, so a run carries both until the move ends.
    "inbox:write",
    "llm_gateway:read",
    # Provenance marker: proves a token was minted here (server-side), not obtained by a
    # user via the consent flow or a personal API key. `internal_run` is an internal scope,
    # so it's rejected by every user-facing scope validator and can't be forged. The LLM
    # gateway requires it on the internal products that share the PostHog Desktop OAuth app
    # (background_agents, signals, slack_app, conversations) so a user's own OAuth token
    # can't route around the posthog_code free-tier model gate through those.
    "internal_run:read",
]

# Write access to the shared scratchpad (`remember` / `forget`) and nothing else. Held apart
# from `SCOUT_INTERNAL_SCOPES` so the report pipeline's research and implementation runs can
# persist what they learn without also getting `emit_signal` and `record_output`, which the
# scout object unlocks. Scouts still carry it — it is folded into their posture below.
SCRATCHPAD_INTERNAL_SCOPES: list[str] = [
    "signal_scratchpad_internal:write",
]

# Writes for the Signals scout harness — sandbox-only because the scope object is in
# `INTERNAL_API_SCOPE_OBJECTS` and so cannot be minted via the personal API key UI or
# granted through the OAuth consent flow. Reads use the public `signal_scout:read` scope.
# Kept OUT of the global `INTERNAL_SCOPES` so it is added ONLY for the `signals_scout`
# preset — unrelated `full`/`read_only` task tokens must never carry scout write access.
SCOUT_INTERNAL_SCOPES: list[str] = [
    "signal_scout_internal:write",
    *SCRATCHPAD_INTERNAL_SCOPES,
]


# The scout report channel (emit_report / edit_report). Held separate from
# `SCOUT_INTERNAL_SCOPES` and added ONLY for the `signals_scout_reports` posture, so a scout
# carries it only when its skill opted into the report tools via `allowed_tools`. A baseline
# scout's token never carries this scope, so the MCP server strips the report tools from its
# toolset entirely — they can't bleed into a run that didn't opt in.
SCOUT_REPORT_SCOPES: list[str] = [
    "signal_scout_report:write",
]

CONTEXT_LAYER_INTERNAL_SCOPE = "context_layer_internal:write"


# The user-facing WRITE scopes a person may grant to ONE scout from its settings, on top of
# the fixed posture above. The fixed posture carries no user-facing write scope, so this set is
# the ceiling of everything a scout can change in the project. Only `SCOUT_DEFAULT_WRITE_SCOPES`
# is granted by default, and a scope outside this set can never be granted at all: a grant is
# validated against this set where it is stored, and `resolve_scopes` intersects against it
# again at mint time, so a stale or hand-edited grant cannot widen a token.
#
# Every entry but `experiment:write` is an artifact-shaped write, which is what makes an unattended
# agent holding one acceptable at all. Its entry below says why it is the exception. Kept out on
# purpose: `hog_function:write` and batch exports, because a destination is arbitrary egress;
# `feature_flag:write` and `survey:write`, because they change what end users see in production;
# `cohort:write` and `action:write` until a scout needs them; and anything organization, user,
# member, or role shaped.
#
# These scopes are object-level rather than tool-level, so each one carries update and delete of
# every matching object the token can reach, not only the objects the scout created. The reach
# is not the same for all of them, and any surface that offers a grant has to say so plainly:
#
#   notebook:write         Every notebook in the scout's project, not only the ones the scout
#                          created: the `notebooks-*` write tools create, edit, run, and delete.
#                          Delete is a recoverable soft-delete. Granted by default (see
#                          `SCOUT_DEFAULT_WRITE_SCOPES`), so a finding can carry a notebook that
#                          documents it.
#   dashboard:write        Every dashboard in the scout's project. Delete is a recoverable
#                          soft-delete.
#   insight:write          Every saved insight in the scout's project. Delete is a recoverable
#                          soft-delete.
#   annotation:write       Every annotation in the scout's project, AND every organization-scoped
#                          annotation in the organization, including ones a sibling project owns
#                          (see `_filter_queryset_by_parents_lookups` in the annotations viewset).
#                          An update can also move an organization annotation to the scout's team.
#   alert:write            Every insight alert in the scout's project. Delete is PERMANENT: the
#                          viewset has no soft-delete, so it removes the alert and its check
#                          history for good. It also attaches and removes the alert's Slack
#                          destinations, bounded to workspaces the project already connected, so a
#                          scout still reaches no URL of its own choosing.
#   llm_skill:write        Every shared skill on the scout's project: body, description, and
#                          bundled files. Custom scouts are skills in that same store, so this
#                          reaches a sibling scout's prompt and the scout's own. Archive marks
#                          every version deleted and they stay readable. It also gates the
#                          review-hog perspective, validator, and blind-spot config endpoints,
#                          which are scoped `llm_skill` because they carry skill bodies. It
#                          reaches no scout config on its own: the scout create and note
#                          endpoints require `signal_scout:write` as well.
#   warehouse_view:write   Every saved query (view) in the scout's project, plus the joins,
#                          managed viewsets, column annotations, and data quality checks that
#                          hang off them. Delete is a recoverable soft-delete that refuses a
#                          view other views depend on. Run and materialize cost warehouse
#                          compute, bounded by the existing run and materialization throttles.
#   warehouse_table:write  Every warehouse table in the scout's project, its schema refresh, its
#                          column annotations, and its data quality checks. Delete is a
#                          recoverable soft-delete that refuses a table a source owns. Deleting
#                          a data quality check is the one PERMANENT delete in this set, and a
#                          check is cheap to recreate.
#   replay_scanner:write   Every Replay vision scanner in the scout's project, plus the shared
#                          rating on observations. Scanning spends the organization's credits,
#                          and delete is PERMANENT (it takes the scanner's observations with it),
#                          so this scope alone misses the bar the others meet. One scope object
#                          covers the whole surface, so the two exclusions live in
#                          `products/replay_vision/backend/scout_writes.py`
#                          instead: a scout cannot delete, and must cap what it creates or enables.
#   customer_task:write    Every Customer analytics task in the scout's project: create, update
#                          (status, due date, assignee, linked account) and archive. There is no
#                          delete: archive is recoverable through restore, and every change is
#                          written to the task's activity history. An update can reassign a task
#                          to any member of the project, so the scout's body has to say whose
#                          tasks it tends.
#   account_note:write     Every note on every Customer analytics account in the scout's project:
#                          create, and replace its tags. It reaches nothing else on the account
#                          (name, properties, relationships), which stay on `account:write`. A note
#                          a scout writes or retags here is tagged `scout` and `scout-<skill name>`
#                          server-side, a scout cannot remove those tags, and the account notes API
#                          refuses a scout's delete (`products/customer_analytics/backend/
#                          presentation/scout_notes.py`). An account note is also a notebook, so
#                          the default `notebook:write` still edits and soft-deletes one through
#                          the notebooks API, without the scout tags.
#   feature_request:write  Customer analytics feature requests in the scout's project: create one,
#                          link an account, and add evidence. The feature request API refuses every
#                          other write from a scout, product areas included
#                          (`refuse_scout_feature_request_write`).
#   hog_flow_proposal:write
#                          Queue a suggested change on a workflow whose owner opted in, for a
#                          person to approve or reject. Deliberately not `hog_flow:write`, which
#                          also publishes, updates and test-sends a workflow: this scope can put
#                          nothing in front of anyone. Creates only; a suggestion is resolved by
#                          a person. A person grants it in the scout's write access settings, the
#                          same way as every other scope here, so no scout holds it by default.
#   ticket:write           Support ticket fields and saved ticket views, plus new private notes.
#                          The API blocks scouts from public replies, outbound compose, customer
#                          identity changes, existing-note changes, and generic ticket comments.
#                          Ticket field changes can still start configured workflows that message
#                          customers. Ticket delete is outside the scope. Saved view delete is
#                          permanent and removes member pins; a view is a name and filter set.
#   canvas:write           Every canvas in a public space of the scout's project, and every canvas
#                          the acting user created in a space they can see (see
#                          `authorized_canvases`): publish a new version, patch a grid layout, write
#                          runtime state, and run the canvas's declared actions where the token also
#                          holds the action's own scope. Every publish is a new version that records
#                          the run's task, so a bad one is reverted from version history. Delete is a
#                          recoverable soft-delete and only reaches canvases the acting user created.
#                          A scout cannot create a canvas: a sandbox may only file one in its task's
#                          space, and a scout task has none. It maintains one a person created.
#   experiment:write       Every experiment in the scout's project, not only the ones the scout
#                          created: create, update, duplicate, archive, and the lifecycle actions
#                          launch, pause, resume, end, and reset. Launch and pause turn the linked
#                          feature flag on and off, so unlike every other entry here this scope
#                          CHANGES WHAT END USERS SEE. It is grantable because a person turns it on
#                          for one scout on purpose, and the picker says so.
#                          `products/experiments/backend/presentation/scout_writes.py` narrows it
#                          for scouts: no delete (archive instead), no copy to another project, no
#                          migration (it creates shared metrics), and no flag cleanup PR (a scout
#                          already holds `task:write`). Without `feature_flag:write` a scout also
#                          cannot ship a variant or change the variants, rollout, or holdout of a
#                          launched experiment or a live flag, because each of those rewrites the
#                          rollout. The extra scopes in `dangerously_get_required_scopes` still
#                          apply, so the grant alone cannot disable a flag on archive or set the
#                          team default repository. It can also create an exposure cohort.
#   event_definition:write Tags on every event definition in the scout's project, and nothing
#                          else. The scope object also covers creating, describing, verifying,
#                          hiding, and deleting a definition, its owner and schema enforcement, and
#                          the property groups and media previews attached to it. Delete is
#                          PERMANENT and a schema can make ingestion reject events, so
#                          `posthog/taxonomy/scout_writes.py` refuses all of that for scouts. A
#                          PATCH may carry `tags` alone, and it replaces the whole list, so a scout
#                          reads the current tags first. A bulk tag change may add or remove, but
#                          not set. Every change is in the definition's activity history.
#
# `annotation:write` and `alert:write` exceed the "recoverable, project-scoped" bar the other
# scopes meet. They stay in the v1 set that #94263 puts to the team, because narrowing the set is
# that decision to make, not a default to assume. Whoever confirms the set has to accept those two
# reaches, or drop the scopes. `llm_skill:write` carries the same kind of open question: a scout
# holding it can rewrite the skill body it runs from. That is accepted while the grant is a
# deliberate per-scout choice a person makes, and the surfaces that offer it say so.
# Grantable although INTERNAL, which normally means "never on a token a person can obtain". A scout
# token is minted server-side from this allowlist and never through the consent flow, and the MCP
# server gates each tool on the token's own scopes rather than on what OAuth advertises, so the grant
# still reaches the run. Listed explicitly so a typo or a genuinely unreachable scope still fails
# `test_grantable_write_scopes_are_mcp_write_scopes`.
SCOUT_GRANTABLE_INTERNAL_SCOPES: frozenset[str] = frozenset({"hog_flow_proposal:write"})

SCOUT_GRANTABLE_WRITE_SCOPES: frozenset[str] = frozenset(
    {
        "notebook:write",
        "dashboard:write",
        "insight:write",
        "annotation:write",
        "alert:write",
        "customer_task:write",
        "account_note:write",
        "feature_request:write",
        "llm_skill:write",
        "warehouse_view:write",
        "warehouse_table:write",
        "replay_scanner:write",
        "hog_flow_proposal:write",
        "ticket:write",
        "canvas:write",
        "experiment:write",
        "event_definition:write",
    }
)

# The grant every new scout config starts with. A person can turn it off for one scout. Unlike the
# rest of a grant, a run that acts as the team fallback keeps these scopes, because the fleet granted
# them and not a person, so the fallback bypasses no approval.
SCOUT_DEFAULT_WRITE_SCOPES: frozenset[str] = frozenset({"notebook:write"})


# Derived from posthog.scopes so the token issued to a sandboxed agent cannot
# drift out of subset of what the MCP server advertises in
# `services/mcp/src/lib/oauth-scopes.generated.ts` (itself generated from
# `OAUTH_SCOPES_SUPPORTED` via `posthog/scopes_projection.py`). Scopes
# already covered by INTERNAL_SCOPES are excluded so resolve_scopes() doesn't
# emit duplicates.
def _build_mcp_scopes(action: Literal["read", "write"]) -> list[str]:
    excluded_scopes = OAUTH_SCOPES_HIDDEN.union(INTERNAL_SCOPES)
    return [f"{obj}:{action}" for obj in GRANTABLE_API_SCOPE_OBJECTS if f"{obj}:{action}" not in excluded_scopes]


MCP_READ_SCOPES: list[str] = _build_mcp_scopes("read")
MCP_WRITE_SCOPES: list[str] = _build_mcp_scopes("write")

TOKEN_EXPIRATION_SECONDS = 60 * 60 * 6  # 6 hours

# The two presets a scout run can hold. Named apart from `McpScopePreset` so a posture that
# carries extra write scopes cannot be built on a non-scout preset: the extras exist for the
# scout sandbox, and letting them ride on `read_only` would break the invariant that a
# read-only task token carries no user-facing write scope.
ScoutScopePreset = Literal["signals_scout", "signals_scout_reports"]
SCOUT_SCOPE_PRESETS: tuple[ScoutScopePreset, ...] = ("signals_scout", "signals_scout_reports")


class ScoutScopePosture(TypedDict):
    """A scout preset plus the write scopes one scout was granted from its settings.

    A plain dict rather than a dataclass because this value is stored on a task's
    `pending_dispatch` JSON column and travels through Temporal payloads. It has to survive
    `json.dumps` / `json.loads` unchanged, and be readable by a worker that was deployed
    before the shape existed.
    """

    preset: ScoutScopePreset
    extra_write_scopes: list[str]


# `ScoutScopePosture` must come before `list[str]`: Temporal's payload converter tries union
# members in order and `list[str]` accepts a dict, so a posture placed after it decodes as its
# keys and the run's token holds the scopes `preset` and `extra_write_scopes` instead.
PosthogMcpScopes = McpScopePreset | ScoutScopePosture | list[str]

MCP_SCOPE_PRESETS = (
    "read_only",
    "full",
    "signals_scout",
    "signals_scout_reports",
    "signals_scout_experiment",
    "signals_research",
    "signals_implementation",
)

# Withheld from `signals_research`, which is otherwise the `read_only` resolution.
# `task:write` and `inbox:write` reach every posture through `INTERNAL_SCOPES`, but they are inert
# wherever the MCP server runs in read-only mode, which strips every tool not annotated read-only.
# `signals_research` turns that mode off so its two scratchpad tools survive, and that alone
# would hand the research stage the whole task-write and inbox-write toolset — including setting
# a report's state. The stage reads data and returns findings; the pipeline persists them afterwards.
RESEARCH_WITHHELD_SCOPES: frozenset[str] = frozenset({"task:write", "inbox:write"})


def scout_scope_posture(
    preset: ScoutScopePreset,
    extra_write_scopes: object = (),
) -> ScoutScopePosture:
    """Build the scope posture one scout run is dispatched with.

    Callers pass whatever the scout's stored grant holds, in whatever shape the JSON column holds
    it. Anything outside `SCOUT_GRANTABLE_WRITE_SCOPES` is dropped here rather than rejected,
    because a person is told their input was invalid where they entered it, not at dispatch. A
    scope removed from the allowlist after it was granted therefore stops reaching new runs with no
    data migration. The value is handed to `_grantable_write_scopes` unshaped: `list()` on a stray
    JSON object would yield its keys, and `{"dashboard:write": false}` would become a grant.
    """
    return {
        "preset": preset,
        "extra_write_scopes": _grantable_write_scopes(extra_write_scopes),
    }


def scout_mcp_scopes(posture: ScoutScopePosture) -> PosthogMcpScopes:
    """The value to dispatch a scout run with: the plain preset unless the posture adds a grant.

    The preset string and a posture with no extras resolve to the same token, so the string loses
    nothing. It is also the shape every worker version reads the same way. The dict is newer, and
    a worker that predates it decodes the dict as `list[str]` and mints a token from its keys, so
    the run loses every scout tool. Sending the dict only when a grant needs it keeps a worker
    that lags one deploy behind from taking the whole fleet down with it.
    """
    if not posture["extra_write_scopes"]:
        return posture["preset"]
    return posture


def _grantable_write_scopes(raw: object) -> list[str]:
    """Intersect a stored grant with the allowlist, tolerating any shape JSON can hold.

    A grant reaches this function straight from a JSON column, so it can be any JSON type and
    its entries can be objects or lists. Non-string entries are dropped before the set is
    built, because an unhashable entry makes `set(raw)` raise and aborts the run that a
    malformed grant is supposed to degrade safely.
    """
    if not isinstance(raw, list | tuple):
        return []
    return sorted({scope for scope in raw if isinstance(scope, str)} & SCOUT_GRANTABLE_WRITE_SCOPES)


def _read_scout_posture(posture: Mapping[str, Any]) -> tuple[McpScopePreset, list[str]]:
    """Read a posture that has been through JSON, and intersect its extras with the allowlist.

    This is the second of the two gates on a per-scout grant, and the one that binds. The
    first gate validates what a person may store. This one runs at mint time, so a grant
    written by an older deploy, edited by hand, or holding a scope the allowlist has since
    dropped still cannot widen the token.

    An unrecognized preset resolves to `read_only` with no extras, matching what
    `resolve_scopes` already does with an unrecognized preset string. A malformed posture
    then costs the run its tools instead of granting it something nobody chose.
    """
    preset = posture.get("preset")
    if preset not in SCOUT_SCOPE_PRESETS:
        return "read_only", []
    return cast(McpScopePreset, preset), _grantable_write_scopes(posture.get("extra_write_scopes"))


def resolve_scopes(
    scopes: PosthogMcpScopes = "read_only",
    *,
    include_internal_scopes: bool = True,
) -> list[str]:
    if isinstance(scopes, dict):
        # The per-scout posture: the fixed scout preset exactly as it resolves below, plus the
        # write scopes this one scout was granted. Additive by design, so reads and the
        # internal scopes stay identical across the fleet and only the grant differs.
        preset, extra_write_scopes = _read_scout_posture(scopes)
        preset_scopes = resolve_scopes(preset, include_internal_scopes=include_internal_scopes)
        return list(dict.fromkeys([*preset_scopes, *extra_write_scopes]))
    internal = list(INTERNAL_SCOPES) if include_internal_scopes else []
    scratchpad = list(SCRATCHPAD_INTERNAL_SCOPES) if include_internal_scopes else []
    if isinstance(scopes, str):
        if scopes == "full":
            resolved = [*MCP_READ_SCOPES, *MCP_WRITE_SCOPES, *internal]
        elif scopes == "signals_implementation":
            # The self-driving implementation run: `full`, plus durable memory. It already
            # writes code and logs its work on the report, so the scratchpad adds reach into
            # one more surface rather than a new class of capability.
            resolved = [*MCP_READ_SCOPES, *MCP_WRITE_SCOPES, *internal, *scratchpad]
        elif scopes in {"signals_research", "signals_assessment"}:
            # The report research run: reads, plus durable memory, and nothing else. See
            # `RESEARCH_WITHHELD_SCOPES` for why `task:write` and `inbox:write` come back out.
            reads = [scope for scope in (*MCP_READ_SCOPES, *internal) if scope not in RESEARCH_WITHHELD_SCOPES]
            if include_internal_scopes:
                reads.append("signal_scout_internal:read")
            resolved = [*reads, *(scratchpad if scopes == "signals_research" else [])]
        elif scopes == "signals_scout_experiment":
            # Trials use a separate private Go token; their tool credential must not reach the legacy gateway.
            reads = [
                scope
                for scope in (*MCP_READ_SCOPES, *internal)
                if scope not in RESEARCH_WITHHELD_SCOPES and scope != "llm_gateway:read"
            ]
            private_writes = (
                [*SCOUT_INTERNAL_SCOPES, *SCOUT_REPORT_SCOPES, "scout_experiment_internal:read"]
                if include_internal_scopes
                else []
            )
            resolved = [*reads, *private_writes]
        elif scopes in SCOUT_SCOPE_PRESETS:
            # The scout sandbox: reads and the scout's own internal write scope. Every user-facing
            # write, notebooks included, comes from the per-scout grant on the posture dict above.
            # The internal scope is added ONLY here (not via the global `INTERNAL_SCOPES`), so
            # unrelated `full`/`read_only` task tokens never carry it. `has_write_scopes(...)`
            # also reports True so the MCP server doesn't enable read-only mode, which would
            # otherwise strip the agent's own internal-write tools (`signal_scout_internal:write`
            # is annotated as not-read-only).
            #
            # `signals_scout_reports` is the same posture plus the report-channel scope, granted
            # only to a scout whose skill opted into emit_report/edit_report. A baseline scout
            # gets `signals_scout` (no report scope), so the MCP server strips the report tools.
            scout_internal = list(SCOUT_INTERNAL_SCOPES) if include_internal_scopes else []
            scout_report = (
                list(SCOUT_REPORT_SCOPES) if (scopes == "signals_scout_reports" and include_internal_scopes) else []
            )
            resolved = [*MCP_READ_SCOPES, *internal, *scout_internal, *scout_report]
        else:
            # "read_only": reads + shared internal scopes only — no scout write scope.
            resolved = [*MCP_READ_SCOPES, *internal]
    else:
        resolved = [*translate_renamed_scopes(scopes), *internal]
    if include_internal_scopes and "organization:write" in resolved:
        resolved.append(CONTEXT_LAYER_INTERNAL_SCOPE)
    return list(dict.fromkeys(resolved))


def has_write_scopes(scopes: PosthogMcpScopes) -> bool:
    if isinstance(scopes, dict):
        # Answer for the posture's preset, not a flat True. A malformed posture resolves to
        # `read_only`, and reporting True there would turn read-only mode off for a token that
        # carries no write scope: the MCP server would advertise write tools the token is then
        # refused for.
        preset, _ = _read_scout_posture(scopes)
        return has_write_scopes(preset)
    if isinstance(scopes, str):
        # `signals_scout` reports True so the MCP server doesn't enable read-only mode for the
        # scout sandbox — the agent IS allowed to call the write tools its preset exists for
        # (remember/forget/emit_finding, plus whatever the per-scout grant adds). Read-only mode
        # is a tool-annotation filter, not a scope filter, and would strip those tools
        # categorically without this opt-out. The two pipeline postures need the same opt-out
        # for their scratchpad tools; `signals_research` pays for it by withholding `task:write`
        # (see `RESEARCH_WITHHELD_SCOPES`), so turning read-only mode off widens nothing else.
        return scopes in (
            "full",
            "signals_scout",
            "signals_scout_reports",
            "signals_scout_experiment",
            "signals_research",
            "signals_implementation",
        )
    # Hogs registers a writable tool under an internal scope. Its presence disables the MCP
    # annotation filter for this run without granting that scope to general-purpose presets.
    return any(
        scope in MCP_WRITE_SCOPES or scope in {"hogs_scout:write", "hogs_task:write"}
        for scope in translate_renamed_scopes(scopes)
    )


def grants_scratchpad_write(scopes: PosthogMcpScopes) -> bool:
    """Whether a posture's resolved scopes carry `scout-scratchpad-remember` / `-forget`.

    Asked by the prompt side before it renders a memory protocol. A run told to record what it
    learned, holding a token that strips the write tools, spends prompt tokens on an instruction
    it cannot follow, so the instruction has to track the posture rather than be assumed.
    """
    return set(SCRATCHPAD_INTERNAL_SCOPES).issubset(resolve_scopes(scopes))


def _get_client_id_for_region(*, region: str | None, us: str, eu: str, dev: str) -> str:
    if region == "EU":
        return eu
    if region == "US":
        return us
    return dev


def _get_oauth_app_for_client_id(client_id: str, app_name: str, region: str | None) -> OAuthApplication:
    if not client_id:
        raise RuntimeError(f"{app_name} app not configured for region {region}")

    try:
        return OAuthApplication.objects.get(client_id=client_id)
    except OAuthApplication.DoesNotExist as err:
        raise RuntimeError(f"{app_name} app not found for region {region} (client_id={client_id})") from err


def get_array_app() -> OAuthApplication:
    region = get_instance_region()
    client_id = _get_client_id_for_region(
        region=region,
        us=ARRAY_APP_CLIENT_ID_US,
        eu=ARRAY_APP_CLIENT_ID_EU,
        dev=ARRAY_APP_CLIENT_ID_DEV,
    )

    return _get_oauth_app_for_client_id(client_id, "Array", region)


def get_posthog_ai_app() -> OAuthApplication:
    region = get_instance_region()
    client_id = _get_client_id_for_region(
        region=region,
        us=POSTHOG_AI_APP_CLIENT_ID_US,
        eu=POSTHOG_AI_APP_CLIENT_ID_EU,
        dev=POSTHOG_AI_APP_CLIENT_ID_DEV,
    )

    return _get_oauth_app_for_client_id(client_id, "PostHog AI", region)


def get_signals_app() -> OAuthApplication | None:
    """The Signals sandbox app for this region, or None when it isn't provisioned here.

    Unlike the Array and PostHog AI resolvers this one never raises: the application rows are
    created per region out of band, so callers fall back to the Array app until the row exists
    rather than failing every Signals run in a region that hasn't been provisioned yet.
    """
    region = get_instance_region()
    client_id = _get_client_id_for_region(
        region=region,
        us=SIGNALS_APP_CLIENT_ID_US,
        eu=SIGNALS_APP_CLIENT_ID_EU,
        dev=SIGNALS_APP_CLIENT_ID_DEV,
    )
    if not client_id:
        return None
    return OAuthApplication.objects.filter(client_id=client_id).first()


def get_sandbox_oauth_app(application: SandboxOAuthApplication = "array") -> OAuthApplication:
    if application == "posthog_ai":
        return get_posthog_ai_app()
    if application == "signals":
        signals_app = get_signals_app()
        if signals_app is not None:
            return signals_app
        # The gateway no longer accepts Array tokens for the `signals` product, so this run's
        # inference calls will be rejected there. Minting still succeeds so the failure surfaces
        # in the run (with this log to explain it) rather than as an opaque kickoff error; the
        # real fix is provisioning the region's Signals application row.
        logger.warning("signals_oauth_app_missing_falling_back_to_array", region=get_instance_region())
    return get_array_app()


def _mint_run_access_token(
    user, team_id: int, *, app: OAuthApplication, scopes: list[str], sandbox_task_id: UUID | None = None
) -> str:
    access_token = mint_oauth_access_token(
        application=app,
        user=user,
        scope=" ".join(dict.fromkeys(scopes)),
        lifetime=timedelta(seconds=TOKEN_EXPIRATION_SECONDS),
        scoped_teams=[team_id],
        sandbox_task_id=sandbox_task_id,
    )
    return access_token.token


def create_oauth_access_token_for_user(
    user,
    team_id: int,
    *,
    scopes: PosthogMcpScopes = "read_only",
    include_internal_scopes: bool = True,
    include_mcp_builtin_agent_scope: bool = False,
    include_interactive_run_scope: bool = False,
    include_slack_run_scope: bool = False,
    include_monitoring_result_scope: bool = False,
    application: SandboxOAuthApplication = "array",
    sandbox_task_id: UUID | None = None,
    withhold_scopes: Collection[str] = (),
) -> str:
    resolved = [
        scope
        for scope in resolve_scopes(scopes, include_internal_scopes=include_internal_scopes)
        if scope not in withhold_scopes
    ]
    if include_mcp_builtin_agent_scope:
        # Provenance marker: the MCP Store uses it to deny the human/member
        # surface and route the agent through its explicit gateway grants. It
        # does not narrow the token's other scopes.
        resolved.append(MCP_BUILT_IN_AGENT_SCOPE)
    if include_interactive_run_scope:
        # Provenance marker only — it grants no access. The LLM gateway meters a run
        # carrying it against the interactive budget instead of the pipeline's.
        resolved.append(INTERACTIVE_RUN_SCOPE)
    if include_slack_run_scope:
        resolved.append(SLACK_RUN_SCOPE)
    if include_monitoring_result_scope:
        resolved.append(SCOUT_MONITORING_RESULT_SCOPE)
    app = get_sandbox_oauth_app(application)
    return _mint_run_access_token(user, team_id, app=app, scopes=list(resolved), sandbox_task_id=sandbox_task_id)


def get_wizard_app() -> OAuthApplication:
    return _get_oauth_app_for_client_id(
        settings.WIZARD_CLOUD_RUN_OAUTH_CLIENT_ID, "PostHog Wizard", get_instance_region()
    )


def _organization_id_for_team(team_id: int) -> str:
    """The organization the run is pinned to. Not the user's current one, which is
    writable through `PATCH /api/users/@me/` and so cannot carry a ban."""
    organization_id = Team.objects.filter(id=team_id).values_list("organization_id", flat=True).first()
    return str(organization_id) if organization_id else ""


class WizardIdentityBlockedError(Exception):
    """An access rule refuses this identity a wizard credential. Distinct from
    the mint's RuntimeError cases because it is permanent, and a caller that retries
    a transient token failure must not retry this one."""


def create_wizard_oauth_access_token_for_user(user, team_id: int) -> str:
    """Mint an OAuth access token under the wizard's own app for a cloud wizard run.

    Deliberately separate from the sandbox/agent token (`create_oauth_access_token_for_user`) so the
    wizard's scopes stay independent of the agent's. Uses the wizard app's configured scope ceiling.

    Gated here rather than only at the HTTP kickoff, which a workflow retry or
    resume reaches with no request in front of it.
    """
    organization_id = _organization_id_for_team(team_id)
    try:
        refused = security_access_refused(
            SecuritySubject(
                email=user.email,
                user_uuid=str(user.uuid),
                organization_ids=(organization_id,),
            ),
            SecuritySurface.AI_GATEWAY,
            call_site="wizard_mint",
        )
    except Exception:
        logger.exception("security_access_check_site_failed", call_site="wizard_mint")
        refused = False
    if refused:
        raise WizardIdentityBlockedError(WIZARD_BLOCKED_DETAIL)

    app = get_wizard_app()

    ceiling = resolve_ceiling(app.ceiling_scopes)
    if ceiling is None or len(ceiling) == 0:
        raise RuntimeError("Wizard app has no scope ceiling. Must be configured in the database.")

    return _mint_run_access_token(user, team_id, app=app, scopes=sorted(ceiling))
