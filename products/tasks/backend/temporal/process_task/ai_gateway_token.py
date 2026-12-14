"""Per-run scoped-token minting for sandboxes routed to the Go ai-gateway.

Routed runs authenticate with a short-lived `phe_` token minted here from the worker's
gateway credential: pinned product and on-behalf-of team, per-run spend cap, one internal
wallet. The matching must agree with `resolveGatewayTarget` in
packages/agent/packages/agent/src/utils/gateway.ts; the agent routes to the Go gateway
only when the product is allowlisted AND a token is present. A run that gets no token
fails at provisioning with `gateway_token_unavailable`.
"""

import time
import random
import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Literal

from django.conf import settings

import requests
from prometheus_client import Counter

from posthog.llm.gateway_client import GatewayNotConfiguredError, resolve_https_ai_gateway_config
from posthog.security.outbound_proxy import internal_requests

from products.tasks.backend.exceptions import GatewayTokenUnavailableError, ProcessTaskTransientError
from products.tasks.backend.logic.services.desktop_gateway_token import (
    POSTHOG_CODE_PRODUCT,
    PRODUCT_CREDIT_BUCKET,
    _cap_override,
    _team_credit_refusal,
    _valid_cap,
    desktop_limit_tier,
    posthog_code_plan,
    valid_caps,
)
from products.tasks.backend.logic.services.gateway_model_pin import (
    FREE_TIER_MODELS,
    PRODUCT_ALLOWED_MODELS,
    family_listing_unavailable,
    gateway_pin,
    model_allowed_by_product_pin,
    product_pin,
)
from products.tasks.backend.logic.services.run_actor import is_slack_interaction_state
from products.tasks.backend.logic.services.sandbox_config import (
    MAX_SANDBOX_TTL_SECONDS,
    sandbox_ai_gateway_dev_token,
    sandbox_ai_gateway_worker_url,
)

if TYPE_CHECKING:
    from posthog.llm.gateway_client import AIGatewayConfig
    from posthog.models.team.team import Team

logger = logging.getLogger(__name__)

AI_GATEWAY_TOKEN_MINTS = Counter(
    "tasks_ai_gateway_token_mints_total",
    "Scoped-token mint attempts for gateway-routed sandbox runs",
    labelnames=["result"],
)

_ORIGIN_TO_GATEWAY_PRODUCT: dict[str, str] = {
    "feature_flags": "posthog_ai",
    "loop": "posthog_code",
    "metrics_import": "posthog_ai",
    "onboarding": "onboarding",
    "account_audit": "account_audit",
    "autoresearch": "autoresearch",
    "posthog_ai": "posthog_ai",
    "review_hog": "review_hog",
    "scout_suggestions": "signals",
    "signal_report": "signals",
    "signals_chat": "signals",
    "signals_scout": "signals",
    "slack": "slack_app",
    "support_reply": "conversations",
    "workflow": "workflows",
}

# Mirrors SIGNALS_STAGE_PRODUCTS + SCOUT_STAGE_PREFIX in gateway.ts.
_SIGNALS_STAGE_PRODUCTS = frozenset(
    {"scout", "research", "implementation", "repo_selection", "custom_agent", "inbox", "chat", "scout_suggestions"}
)
_SCOUT_STAGE_PREFIX = "scout:"
_EVERY_PRODUCT_ENTRY = "*"

# Products whose runs may mint an internally funded token. Mint scope needs
# server-side provenance: `internal` and some origin_product values are
# API-settable, so an unmapped origin marked internal resolves to
# background_agents and mints only from an origin validate_origin_product reserves
# (BACKGROUND_AGENTS_ORIGINS). Signals products qualify because their
# stages are set only by server flows: pipeline stages by the flows that start
# them, `inbox` / `chat` by `Task.create_run`. A caller owning a report can reach
# `signals_inbox`, so the per-run cap and the product's daily budget bound those two.
# review_hog qualifies because validate_origin_product reserves the origin and
# the resolver requires the server-stamped `internal` flag; rows predating the
# reservation resolve to posthog_code and mint under its gates. account_audit and
# autoresearch qualify the same way, and mint_refusal also requires their own origin.
# slack_app needs server provenance too (has_slack_provenance), older rows included.
# workflows qualifies because validate_origin_product reserves its origin for the
# workflow_tasks endpoint. posthog_ai is API-settable but not internally funded: its token
# bills the run's own team to AI credits, and the mint refuses an exhausted balance.
# posthog_code is the customer's own product: the token bills the run's team, and the rollout
# flag, the plan pin and the credit bucket gate the mint.
MINTABLE_PRODUCTS = frozenset(
    {
        "posthog_ai",
        "account_audit",
        "autoresearch",
        "onboarding",
        "conversations",
        "background_agents",
        "posthog_code",
        "review_hog",
        "slack_app",
        "signals_scout",
        "signals_research",
        "signals_implementation",
        "signals_repo_selection",
        "signals_custom_agent",
        "workflows",
        "signals_inbox",
        "signals_chat",
        "signals_scout_suggestions",
    }
)

BACKGROUND_AGENTS_ORIGINS = frozenset({"business_knowledge", "context_layer", "knowledge_writer", "task_analysis"})

# Exempt from the background run-duration cap, so their tokens need the longer interactive
# ceiling. Mirrors the stages `Task.create_run` stamps.
INTERACTIVE_MINTABLE_PRODUCTS = frozenset({"signals_inbox", "signals_chat"})

# Interactive and user runs with no wall-clock cap; their tokens last the sandbox lifetime, and
# each new sandbox mints its own token.
SANDBOX_BOUND_MINTABLE_PRODUCTS = frozenset({"posthog_ai", "slack_app", "posthog_code"})

AI_CREDITS_BILLED_PRODUCTS = frozenset(p for p, bucket in PRODUCT_CREDIT_BUCKET.items() if bucket == "ai_credits")

_PRODUCT_ALLOWED_MODELS = PRODUCT_ALLOWED_MODELS

# Bounded to a few seconds (2 attempts x 3s + one short backoff) so a gateway outage fails
# provisioning fast instead of stalling it.
_MINT_ATTEMPTS = 2
_MINT_TIMEOUT_SECONDS = 3


def _origin_gateway_product(origin_product: str | None, *, internal: bool) -> str:
    gateway_product = _ORIGIN_TO_GATEWAY_PRODUCT.get(origin_product or "")
    # Stored rows may carry a caller-set review_hog origin predating its
    # reservation; only the server-stamped `internal` flag admits the mintable product.
    if gateway_product == "review_hog" and not internal:
        logger.warning("review_hog origin without server-stamped internal flag; resolving posthog_code")
        return "posthog_code"
    if origin_product in ("account_audit", "autoresearch") and not internal:
        logger.warning("%s origin without server-stamped internal flag; resolving posthog_code", origin_product)
        return "posthog_code"
    if gateway_product is None:
        return "background_agents" if internal else "posthog_code"
    return gateway_product


def resolve_sandbox_ai_product(
    origin_product: str | None,
    ai_stage: str | None,
    *,
    internal: bool = False,
    billing_product: str | None = None,
    profile_billing_product: str | None = None,
) -> str:
    """The `ai_product` the agent server will resolve for this run."""
    if origin_product in ("signal_report", "signals_scout") and billing_product == "posthog_ai":
        return "posthog_ai"
    gateway_product = profile_billing_product or _origin_gateway_product(origin_product, internal=internal)
    if gateway_product == "signals" and ai_stage:
        stage = "scout" if ai_stage.startswith(_SCOUT_STAGE_PREFIX) else ai_stage
        if stage in _SIGNALS_STAGE_PRODUCTS:
            return f"signals_{stage}"
    return gateway_product


def _routing_entries(products_csv: str) -> set[str]:
    return {entry.strip() for entry in products_csv.split(",") if entry.strip()}


def _routes_every_product(entries: set[str]) -> bool:
    return _EVERY_PRODUCT_ENTRY in entries and settings.DEBUG


def sandbox_routed_products(ai_product: str, products_csv: str) -> str:
    entries = _routing_entries(products_csv)
    if _routes_every_product(entries):
        return ",".join(sorted((entries - {_EVERY_PRODUCT_ENTRY}) | {ai_product}))
    return products_csv


def sandbox_product_routed(ai_product: str, ai_stage: str | None, products_csv: str) -> bool:
    """Whether the allowlist routes this run to the Go gateway.

    Entries may qualify scouts by skill (`signals_scout:web-analytics`); a plain product
    entry matches every run of that product.
    """
    entries = _routing_entries(products_csv)
    if ai_product in entries or _routes_every_product(entries):
        return True
    if ai_stage and ai_stage.startswith(_SCOUT_STAGE_PREFIX):
        skill = ai_stage[len(_SCOUT_STAGE_PREFIX) :]
        return f"{ai_product}:{skill}" in entries
    return False


def is_slack_origin(origin_product: str | None) -> bool:
    """Whether this origin is the reserved one the Slack app's server flows set."""
    return _ORIGIN_TO_GATEWAY_PRODUCT.get(origin_product or "") == "slack_app"


def has_slack_provenance(
    state: dict[str, Any] | None, *, internal: bool = False, prior_slack_run: bool = False
) -> bool:
    """Whether a server flow put this run on the Slack product.

    The API refuses the `slack` origin for client tasks and never writes `internal`, so an internal
    run is server-created. A later run of a Slack task has no stamp, so an earlier stamped run counts.
    """
    return is_slack_interaction_state(state) or internal or prior_slack_run


def model_allowed_by_pin(pin: list[str], model: str | None) -> bool:
    from products.tasks.backend.model_catalog import normalize_model_id  # noqa: PLC0415

    return bool(model) and normalize_model_id(model or "") in {normalize_model_id(entry) for entry in pin}


def _posthog_code_team(team_id: int) -> "Team | None":
    from posthog.models import Team  # noqa: PLC0415

    return Team.objects.select_related("organization").filter(id=team_id).first()


def _posthog_code_refusal(team_id: int, model: str | None) -> str | None:
    """A free plan's pin has no model an unpinned or paid-model run could fall back to."""
    team = _posthog_code_team(team_id)
    if team is None:
        return "team_not_found"
    if posthog_code_plan(team) == "free" and not model_allowed_by_pin(FREE_TIER_MODELS, model):
        return "model_outside_free_pin"
    return None


def posthog_code_allowed_models(team_id: int) -> list[str] | None:
    team = _posthog_code_team(team_id)
    if team is not None and posthog_code_plan(team) == "free":
        return list(FREE_TIER_MODELS)
    return None


def posthog_code_limit_tier(team_id: int, distinct_id: str | None) -> str | None:
    """The run user's per-user limit tier on the gateway; None when the team is gone."""
    team = _posthog_code_team(team_id)
    if team is None:
        return None
    return desktop_limit_tier(
        organization=team.organization, team=team, distinct_id=distinct_id, email=_account_email(distinct_id)
    )


def _account_email(distinct_id: str | None) -> str | None:
    """The run user's account email; the person's stored email is client-writable."""
    if not distinct_id:
        return None
    from posthog.models import User  # noqa: PLC0415

    return User.objects.filter(distinct_id=distinct_id).values_list("email", flat=True).first()


def mint_refusal(
    ai_product: str,
    *,
    team_id: int,
    state: dict[str, Any] | None,
    model: str | None,
    runtime: str | None,
    internal: bool = False,
    prior_slack_run: bool = False,
    origin_product: str | None = None,
) -> str | None:
    """Why a routed run must not mint."""
    if ai_product == "account_audit" and (origin_product != "account_audit" or not internal):
        return "no_account_audit_provenance"
    if ai_product == "autoresearch" and (origin_product != "autoresearch" or not internal):
        return "no_autoresearch_provenance"
    if ai_product == "conversations" and (origin_product != "support_reply" or not internal):
        return "no_conversations_provenance"
    if ai_product == "background_agents" and (origin_product not in BACKGROUND_AGENTS_ORIGINS or not internal):
        return "no_background_agents_provenance"
    if ai_product == "slack_app" and not has_slack_provenance(
        state, internal=internal, prior_slack_run=prior_slack_run
    ):
        return "no_slack_provenance"
    if ai_product == POSTHOG_CODE_PRODUCT:
        refusal = _posthog_code_refusal(team_id, model)
        if refusal:
            return refusal
    elif runtime == "pi" and not (
        ai_product in {"signals_scout", "posthog_ai"} and origin_product == "signals_scout" and internal
    ):
        return "pi_runtime"
    # The gateway denies an off-pin model with no fallback.
    if not model_allowed_by_product_pin(ai_product, model):
        return "model_listing_unavailable" if family_listing_unavailable(ai_product) else "model_outside_pin"
    bucket = PRODUCT_CREDIT_BUCKET.get(ai_product)
    if bucket is None:
        return None
    # An unknown balance is no licence to spend.
    try:
        return _team_credit_refusal(team_id, bucket)
    except Exception:
        logger.warning(
            "ai_gateway_token: credit lookup failed",
            extra={"team_id": team_id, "bucket": bucket},
            exc_info=True,
        )
        return f"{bucket}_unknown"


def _token_ttl_seconds(ai_product: str) -> int:
    """Token lifetime: the explicit setting, else this product's own run-duration cap plus a
    settle buffer, so a capped run cannot outlive its token (expiry under a live run fails
    every remaining LLM call with no fallback). Only interactive products are exempt from
    the background cap, so only they derive a longer ceiling; giving every token the longest
    one would widen the window on a leaked background token for no run that could use it.
    A disabled cap derives the 24h mint maximum. Clamped to mint bounds (60s..24h).
    """
    configured = int(settings.SANDBOX_AI_GATEWAY_TOKEN_TTL_SECONDS or 0)
    if configured <= 0:
        if ai_product in SANDBOX_BOUND_MINTABLE_PRODUCTS:
            run_cap = MAX_SANDBOX_TTL_SECONDS
        elif ai_product in INTERACTIVE_MINTABLE_PRODUCTS:
            # These runs are exempt from the background cap, so their own ceiling is the only
            # one that bounds them; zero means unbounded and derives the mint maximum.
            run_cap = int(getattr(settings, "TASKS_INTERACTIVE_SIGNALS_MAX_RUN_DURATION_SECONDS", 0) or 0)
        else:
            run_cap = int(getattr(settings, "TASKS_MAX_RUN_DURATION_SECONDS", 0) or 0)
        configured = run_cap + 3600 if run_cap > 0 else 86400
    return max(60, min(configured, 86400))


def token_cap_usd(team_id: int, ai_product: str) -> str:
    """Per-run cap: the product override, else the team override, else the default.

    The product override wins because run cost tracks the kind of work, not who
    it runs for — implementation runs regularly outspend every other stage. The
    team override raises a single team (team 2's custom scouts run hotter than
    the external fleet) without raising everyone's ceiling.
    """
    # An invalid env entry is dropped and reported, so the product keeps its code default.
    product_cap = valid_caps(settings.SANDBOX_AI_GATEWAY_TOKEN_CAP_USD_PRODUCT_OVERRIDES, "product cap overrides").get(
        ai_product
    )
    if product_cap is None and ai_product in settings.SANDBOX_AI_GATEWAY_TOKEN_CAP_USD_PRODUCT_DEFAULTS:
        product_cap = _valid_cap(
            settings.SANDBOX_AI_GATEWAY_TOKEN_CAP_USD_PRODUCT_DEFAULTS[ai_product], "product cap defaults"
        )
    if product_cap is not None:
        return product_cap
    team_cap = _cap_override(settings.SANDBOX_AI_GATEWAY_TOKEN_CAP_USD_OVERRIDES, str(team_id), "cap overrides")
    if team_cap is not None:
        return team_cap
    return str(settings.SANDBOX_AI_GATEWAY_TOKEN_CAP_USD)


def revoke_scoped_token(token: str, *, gateway_config: "AIGatewayConfig | None" = None) -> None:
    if gateway_config is None and token == sandbox_ai_gateway_dev_token():
        return
    gateway_url = gateway_config.url if gateway_config is not None else sandbox_ai_gateway_worker_url()
    base_url = gateway_url.rstrip("/").removesuffix("/v1")
    mint_key = gateway_config.api_key if gateway_config is not None else settings.SANDBOX_AI_GATEWAY_MINT_KEY
    if not base_url or not mint_key:
        raise GatewayNotConfiguredError("The AI gateway mint configuration is required to revoke a private token")
    post = internal_requests.post if gateway_config is not None else requests.post
    for attempt in range(_MINT_ATTEMPTS):
        try:
            response = post(
                f"{base_url}/v1/tokens/revoke",
                json={"token": token},
                headers={"Authorization": f"Bearer {mint_key}"},
                timeout=_MINT_TIMEOUT_SECONDS,
                allow_redirects=False,
            )
        except requests.RequestException:
            pass
        else:
            if response.status_code == 200:
                try:
                    if response.json().get("revoked") is True:
                        return
                except (ValueError, AttributeError):
                    pass
                break
            if response.status_code != 429 and response.status_code < 500:
                break
        if attempt < _MINT_ATTEMPTS - 1:
            time.sleep((0.5 * 2**attempt) + random.uniform(0, 0.25))
    raise GatewayNotConfiguredError("The private AI gateway credential could not be revoked")


def revoke_scoped_token_hashes(token_hashes: list[str]) -> bool:
    sandbox_url = sandbox_ai_gateway_worker_url()
    gateway = None if sandbox_url else resolve_https_ai_gateway_config()
    gateway_url = sandbox_url or (gateway.url if gateway is not None else "")
    base_url = gateway_url.rstrip("/").removesuffix("/v1")
    mint_key = settings.SANDBOX_AI_GATEWAY_MINT_KEY
    if not base_url or not mint_key or not token_hashes:
        return False
    post = requests.post if sandbox_url else internal_requests.post
    try:
        response = post(
            f"{base_url}/v1/tokens/revoke",
            json={"token_hashes": token_hashes},
            headers={"Authorization": f"Bearer {mint_key}"},
            timeout=_MINT_TIMEOUT_SECONDS,
            allow_redirects=False,
        )
    except requests.RequestException:
        return False
    return response.status_code == 200


def _remember_run_token(run_id: str, token: str) -> bool:
    from products.tasks.backend.run_token_fencing import record_run_gateway_token

    try:
        record_run_gateway_token(run_id, token)
    except Exception:
        logger.warning("could not record the gateway mint on run %s", run_id, exc_info=True)
        return False
    return True


def _revoke_unrecorded_token(token: str) -> None:
    try:
        revoke_scoped_token(token)
    except GatewayNotConfiguredError:
        logger.warning("an unrecorded gateway mint could not be revoked")


def mint_scoped_token(
    *,
    ai_product: str,
    team_id: int,
    user: str | None = None,
    allowed_models: list[str] | None = None,
    family_models: Sequence[str] | None = None,
    limit_tier: str | None = None,
    capture_mode: Literal["none"] | None = None,
    expires_in_seconds: int | None = None,
    gateway_config: "AIGatewayConfig | None" = None,
    raise_on_failure: bool = False,
    run_id: str | None = None,
) -> str | None:
    """Mint a `phe_` scoped token pinned to (ai_product, obo=team_id), or None on failure.

    `user` pins the acting identity (the run's distinct id) so routed runs keep
    per-user ledger and budget attribution instead of pooling under the team.
    `allowed_models` narrows the product's pin (a free Desktop plan).
    Retries mint rate limits (429) and transient upstream errors with jittered
    backoff. Private callers require an acknowledged capture pin and fail closed on None.
    `raise_on_failure` preserves retryability for callers that cannot use a fallback gateway.
    """
    if gateway_config is None and (dev_token := sandbox_ai_gateway_dev_token()):
        return dev_token
    gateway_url = gateway_config.url if gateway_config is not None else sandbox_ai_gateway_worker_url()
    base_url = gateway_url.rstrip("/").removesuffix("/v1")
    mint_key = gateway_config.api_key if gateway_config is not None else settings.SANDBOX_AI_GATEWAY_MINT_KEY
    if not base_url or not mint_key:
        return None
    post = internal_requests.post if gateway_config is not None else requests.post

    body: dict[str, Any] = {
        "cap_usd": token_cap_usd(team_id, ai_product),
        "ttl_seconds": max(60, min(expires_in_seconds, 86400))
        if expires_in_seconds is not None
        else _token_ttl_seconds(ai_product),
        "product": ai_product,
        "obo": str(team_id),
    }
    if user:
        body["user"] = user
    if run_id:
        body["run"] = run_id
    if allowed_models is not None:
        pin: list[str] | None = allowed_models
    elif family_models is not None:
        pin = [*(_PRODUCT_ALLOWED_MODELS.get(ai_product) or []), *family_models]
    else:
        pin = product_pin(ai_product)
    if pin:
        body["allowed_models"] = gateway_pin(pin)
    if limit_tier:
        body["limit_tier"] = limit_tier
    if capture_mode is not None:
        body["capture_mode"] = capture_mode
    last_error: str = ""
    retryable = True
    for attempt in range(_MINT_ATTEMPTS):
        try:
            response = post(
                f"{base_url}/v1/tokens",
                json=body,
                headers={"Authorization": f"Bearer {mint_key}"},
                timeout=_MINT_TIMEOUT_SECONDS,
            )
        except requests.RequestException as e:
            last_error = str(e)
        else:
            if 200 <= response.status_code < 300:
                try:
                    payload = response.json()
                    token = payload.get("token")
                    last_error = "mint response had no token"
                except (ValueError, AttributeError):
                    token = None
                    last_error = "mint response was not a JSON object"
                if isinstance(token, str) and token:
                    if capture_mode is not None and payload.get("capture_mode") != capture_mode:
                        # Older gateways ignore unknown fields; never use their unprotected token.
                        revoke_scoped_token(token, gateway_config=gateway_config)
                        last_error = "mint response did not acknowledge capture suppression"
                        retryable = False
                        break
                    if run_id and gateway_config is None and not _remember_run_token(run_id, token):
                        _revoke_unrecorded_token(token)
                        last_error = "the token could not be recorded on its run"
                        break
                    AI_GATEWAY_TOKEN_MINTS.labels(result="ok").inc()
                    return token
            elif response.status_code in (429,) or response.status_code >= 500:
                last_error = f"HTTP {response.status_code}"
            else:
                # 4xx other than 429 will not improve on retry (bad credential, bad body).
                retryable = False
                last_error = (
                    f"HTTP {response.status_code}"
                    if capture_mode is not None
                    else f"HTTP {response.status_code}: {response.text[:200]}"
                )
                break
        if attempt < _MINT_ATTEMPTS - 1:
            time.sleep((0.5 * 2**attempt) + random.uniform(0, 0.25))

    AI_GATEWAY_TOKEN_MINTS.labels(result="error").inc()
    # The deploy's log formatter drops `extra`, so the message carries the fields.
    # nosemgrep: python.lang.security.audit.logging.logger-credential-leak.python-logger-credential-disclosure -- logs product, team id and the mint error, never the token or mint key
    logger.warning(
        "ai_gateway_token: mint failed (ai_product=%s team_id=%s error=%s)",
        ai_product,
        team_id,
        last_error,
        extra={"ai_product": ai_product, "team_id": team_id, "error": last_error},
    )
    if raise_on_failure:
        context = {"team_id": team_id, "reason": "mint_failed"}
        if retryable:
            raise ProcessTaskTransientError(
                "The AI gateway could not mint a scoped token. Try again in a few minutes.",
                context,
                RuntimeError("mint_failed"),
                capture=False,
            )
        raise GatewayTokenUnavailableError("The AI gateway rejected the scoped token request.", context)
    return None
