from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
import time_machine
from unittest.mock import MagicMock, patch

from django.core.exceptions import ImproperlyConfigured
from django.db import OperationalError
from django.test import override_settings

import requests

from posthog.constants import AvailableFeature
from posthog.llm.gateway_client import AIGatewayConfig, GatewayNotConfiguredError
from posthog.models import Organization, Team, User
from posthog.security.outbound_proxy import internal_requests
from posthog.temporal.common.posthog_client import is_expected_activity_failure

from products.signals.backend.facade.testing import claim_trial, trial_incomplete_sources
from products.signals.backend.facade.trial import TrialExecutionRefused
from products.signals.backend.models import SignalReport, SignalScoutRun, SignalSpend
from products.signals.backend.scout_harness.suggestions import SUGGESTIONS_AI_STAGE
from products.signals.backend.spend import record_task_spend
from products.tasks.backend.constants import RESERVED_SANDBOX_ENVIRONMENT_VARIABLE_KEYS
from products.tasks.backend.exceptions import (
    GatewayTokenUnavailableError,
    ProcessTaskError,
    ProcessTaskFatalError,
    ProcessTaskTransientError,
)
from products.tasks.backend.facade.gateway import mint_private_gateway_token, revoke_private_gateway_token
from products.tasks.backend.facade.model_listing_testing import serve_gateway_listing
from products.tasks.backend.facade.profiles import get_task_profile
from products.tasks.backend.logic.services.desktop_gateway_token import valid_caps
from products.tasks.backend.logic.services.gateway_model_pin import (
    FREE_TIER_MODELS,
    FREE_TIER_PIN_KEY,
    MAX_GATEWAY_PIN_LENGTH,
    SDK_IMPLICIT_MODELS,
    gateway_pin,
    minted_family_models,
    pinned_run_allows_model,
    product_pin,
)
from products.tasks.backend.logic.services.gateway_models import GatewayModel
from products.tasks.backend.logic.services.sandbox_config import MAX_SANDBOX_TTL_SECONDS
from products.tasks.backend.models import INTERACTIVE_SIGNALS_AI_STAGE_BY_ORIGIN, Task, TaskRun
from products.tasks.backend.temporal.process_task import utils
from products.tasks.backend.temporal.process_task.ai_gateway_token import (
    _PRODUCT_ALLOWED_MODELS,
    AI_CREDITS_BILLED_PRODUCTS,
    INTERACTIVE_MINTABLE_PRODUCTS,
    MINTABLE_PRODUCTS,
    PRODUCT_CREDIT_BUCKET,
    SANDBOX_BOUND_MINTABLE_PRODUCTS,
    _team_credit_refusal,
    mint_refusal,
    mint_scoped_token,
    model_allowed_by_pin,
    resolve_sandbox_ai_product,
    sandbox_product_routed,
    token_cap_usd,
)
from products.tasks.backend.temporal.process_task.utils import ai_gateway_env_vars

if TYPE_CHECKING:
    from pytest_django.fixtures import Settings


class TestResolveSandboxAiProduct:
    """Must agree with resolveAiProduct in
    packages/agent/packages/agent/src/utils/gateway.ts — a disagreement makes a
    routed run mint no token (the run fails) or mint an unused token."""

    @pytest.mark.parametrize(
        "origin_product,ai_stage,expected",
        [
            ("signals_scout", "scout", "signals_scout"),
            ("signals_scout", "scout:web-analytics", "signals_scout"),
            ("scout_suggestions", "scout_suggestions", "signals_scout_suggestions"),
            ("signal_report", "inbox", "signals_inbox"),
            ("signals_chat", "chat", "signals_chat"),
            ("signals_chat", None, "signals"),
            ("signal_report", "research", "signals_research"),
            ("signal_report", "implementation", "signals_implementation"),
            ("signal_report", "repo_selection", "signals_repo_selection"),
            ("signal_report", "custom_agent", "signals_custom_agent"),
            ("signal_report", None, "signals"),
            ("signal_report", "match", "signals"),
            ("loop", None, "posthog_code"),
            ("slack", None, "slack_app"),
            ("workflow", None, "workflows"),
            ("support_reply", None, "conversations"),
            ("onboarding", None, "onboarding"),
            ("posthog_ai", None, "posthog_ai"),
            ("metrics_import", None, "posthog_ai"),
            ("feature_flags", None, "posthog_ai"),
            ("feature_flags", "implementation", "posthog_ai"),
        ],
    )
    def test_mapping(self, origin_product, ai_stage, expected):
        assert resolve_sandbox_ai_product(origin_product, ai_stage) == expected

    def test_review_hog_requires_the_server_stamped_internal_flag(self):
        assert resolve_sandbox_ai_product("review_hog", "validation-c1", internal=True) == "review_hog"
        assert resolve_sandbox_ai_product("review_hog", None, internal=True) == "review_hog"
        assert resolve_sandbox_ai_product("review_hog", "validation-c1") == "posthog_code"
        assert resolve_sandbox_ai_product("review_hog", None, internal=False) == "posthog_code"

    @pytest.mark.parametrize("origin_product", ["account_audit", "autoresearch"])
    def test_reserved_origin_requires_the_server_stamped_internal_flag(self, origin_product):
        assert resolve_sandbox_ai_product(origin_product, None, internal=True) == origin_product
        assert resolve_sandbox_ai_product(origin_product, None, internal=False) == "posthog_code"

    def test_unmapped_internal_is_background_agents(self):
        assert resolve_sandbox_ai_product("image_builder", None, internal=True) == "background_agents"

    def test_unmapped_external_is_posthog_code(self):
        assert resolve_sandbox_ai_product("user_created", None) == "posthog_code"

    def test_stage_does_not_split_non_signals_products(self):
        assert resolve_sandbox_ai_product("loop", "implementation") == "posthog_code"
        assert resolve_sandbox_ai_product("review_hog", "implementation", internal=True) == "review_hog"

    @pytest.mark.parametrize(
        "origin_product,ai_stage,billing_product,profile_billing_product,expected",
        [
            ("user_created", None, None, "background_agents", "background_agents"),
            ("signals_chat", "research", None, "signals", "signals_research"),
            ("signal_report", None, "posthog_ai", "signals", "posthog_ai"),
        ],
    )
    def test_profile_billing_product_replaces_the_origin_product(
        self, origin_product, ai_stage, billing_product, profile_billing_product, expected
    ):
        assert (
            resolve_sandbox_ai_product(
                origin_product,
                ai_stage,
                billing_product=billing_product,
                profile_billing_product=profile_billing_product,
            )
            == expected
        )


class TestSharedRoutingContract:
    """Both matchers consume gateway-routing-cases.json (see the TS suite), so the
    TypeScript resolver and this Python mirror cannot drift while staying green."""

    _CASES = json.loads(
        (Path(__file__).parents[6] / "packages/agent/packages/agent/src/utils/gateway-routing-cases.json").read_text()
    )

    @pytest.mark.parametrize(
        "case", _CASES["resolve_ai_product"], ids=lambda c: f"{c['origin_product']}/{c['ai_stage']}"
    )
    def test_resolve_matches_contract(self, case):
        assert [
            resolve_sandbox_ai_product(case["origin_product"], None, internal=case["internal"]),
            resolve_sandbox_ai_product(case["origin_product"], case["ai_stage"], internal=case["internal"]),
        ] == [case["product"], case["expected"]]

    @pytest.mark.parametrize("case", _CASES["routed"], ids=lambda c: f"{c['origin_product']}/{c['ai_stage']}")
    def test_routed_matches_contract(self, case):
        ai_product = resolve_sandbox_ai_product(
            case["origin_product"],
            case["ai_stage"],
            internal=case["internal"],
        )
        assert sandbox_product_routed(ai_product, case["ai_stage"], case["allowlist"]) == case["expected"]


class TestSandboxProductRouted:
    def test_plain_entry_matches_product(self):
        assert sandbox_product_routed("signals_research", "research", "signals_research,signals_scout")

    def test_plain_entry_matches_every_scout_skill(self):
        assert sandbox_product_routed("signals_scout", "scout:logs", "signals_scout")

    def test_skill_qualified_entry_matches_only_its_skill(self):
        entries = "signals_scout:web-analytics"
        assert sandbox_product_routed("signals_scout", "scout:web-analytics", entries)
        assert not sandbox_product_routed("signals_scout", "scout:logs", entries)
        assert not sandbox_product_routed("signals_scout", "scout", entries)

    def test_unlisted_product_is_not_routed(self):
        assert not sandbox_product_routed("posthog_code", None, "signals_scout")

    def test_whitespace_and_blank_entries_tolerated(self):
        assert sandbox_product_routed("signals_custom_agent", "custom_agent", " , signals_custom_agent , ")


_EVERY_TEST_PRODUCT = {"posthog_code", "slack_app", "signals_scout", "signals"}


class TestEveryProductRouting:
    @pytest.mark.parametrize("debug", [True, False])
    @pytest.mark.parametrize(
        "products_csv,routed_in_debug,routed_outside_debug",
        [
            ("*", _EVERY_TEST_PRODUCT, set()),
            (
                "slack_app,signals_scout:web-analytics",
                {"slack_app", "signals_scout"},
                {"slack_app", "signals_scout"},
            ),
            ("*,signals_scout:web-analytics", _EVERY_TEST_PRODUCT, {"signals_scout"}),
        ],
    )
    @pytest.mark.parametrize(
        "ai_product,ai_stage",
        [("posthog_code", None), ("slack_app", None), ("signals_scout", "scout:web-analytics"), ("signals", None)],
    )
    def test_wildcard_routes_every_product_only_in_debug(
        self, settings: Settings, debug, products_csv, routed_in_debug, routed_outside_debug, ai_product, ai_stage
    ) -> None:
        settings.DEBUG = debug
        routed = routed_in_debug if debug else routed_outside_debug
        assert sandbox_product_routed(ai_product, ai_stage, products_csv) is (ai_product in routed)

    @pytest.mark.parametrize("debug", [True, False])
    def test_wildcard_run_tells_the_agent_its_product_only_in_debug(self, mint_settings, debug) -> None:
        mint_settings.DEBUG = debug
        mint_settings.SANDBOX_AI_GATEWAY_PRODUCTS = "*"
        with patch("products.tasks.backend.temporal.process_task.utils.mint_scoped_token", return_value="phe_abc"):
            if debug:
                env = ai_gateway_env_vars(team_id=123, origin_product="signals_scout", ai_stage="scout:logs")
                assert env["AI_GATEWAY_PRODUCTS"] == "signals_scout"
            else:
                with pytest.raises(ProcessTaskFatalError, match="isn't configured"):
                    ai_gateway_env_vars(team_id=123, origin_product="signals_scout", ai_stage="scout:logs")

    @pytest.mark.parametrize(
        "origin_product,internal,profile_billing_product,reason",
        [
            ("signal_report", False, None, "not_configured"),
            ("user_created", False, "account_audit", "no_account_audit_provenance"),
            ("user_created", False, "autoresearch", "no_autoresearch_provenance"),
            ("user_created", False, "conversations", "no_conversations_provenance"),
            ("user_created", True, None, "no_background_agents_provenance"),
            ("slack", False, None, "no_slack_provenance"),
        ],
    )
    def test_wildcard_keeps_mintable_and_provenance_gates(
        self, mint_settings, origin_product, internal, profile_billing_product, reason
    ) -> None:
        mint_settings.DEBUG = True
        mint_settings.SANDBOX_AI_GATEWAY_PRODUCTS = "*"
        with (
            patch("products.tasks.backend.temporal.process_task.utils.mint_scoped_token") as mint,
            pytest.raises(ProcessTaskError) as refused,
        ):
            ai_gateway_env_vars(
                team_id=123,
                origin_product=origin_product,
                internal=internal,
                profile_billing_product=profile_billing_product,
            )
        assert refused.value.context["reason"] == reason
        mint.assert_not_called()


@pytest.fixture(autouse=True)
def run_tokens_are_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "products.tasks.backend.temporal.process_task.ai_gateway_token._remember_run_token",
        lambda run_id, token: True,
    )


def _mint_call(product: str, **kwargs: Any) -> dict[str, Any]:
    family_models = minted_family_models(product)
    return {"ai_product": product, **kwargs, **({"family_models": family_models} if family_models else {})}


_NEW_SOL_LISTING = (GatewayModel(id="gpt-6.3-sol", owned_by="openai", context_window=1050000, family="gpt-sol"),)


@pytest.fixture
def mint_settings(settings):
    settings.AI_GATEWAY_URL = "https://ai-gateway.dev.posthog.dev/v1"
    settings.SANDBOX_AI_GATEWAY_URL = "https://ai-gateway.dev.posthog.dev"
    settings.SANDBOX_AI_GATEWAY_PRODUCTS = "signals_scout,signals_research"
    settings.SANDBOX_AI_GATEWAY_MINT_KEY = "phs_test_mint"
    settings.SANDBOX_AI_GATEWAY_TOKEN_CAP_USD = "3"
    settings.SANDBOX_AI_GATEWAY_TOKEN_TTL_SECONDS = 14400
    settings.SANDBOX_AI_GATEWAY_TOKEN_CAP_USD_OVERRIDES = ""
    settings.SANDBOX_AI_GATEWAY_TOKEN_CAP_USD_PRODUCT_OVERRIDES = ""
    return settings


@pytest.fixture(
    params=[None, AIGatewayConfig(url="https://service-gateway.example.com/v1/", api_key="phs_test_service")],
    ids=["sandbox-settings", "service-settings"],
)
def gateway_config(request: pytest.FixtureRequest, mint_settings: Settings) -> AIGatewayConfig | None:
    config: AIGatewayConfig | None = request.param
    if config is not None:
        mint_settings.SANDBOX_AI_GATEWAY_URL = ""
        mint_settings.SANDBOX_AI_GATEWAY_MINT_KEY = ""
    return config


class TestMintScopedToken:
    def _response(self, status_code=201, body=None):
        response = MagicMock()
        response.status_code = status_code
        response.json.return_value = body or {}
        response.text = ""
        return response

    @pytest.mark.parametrize("private", [False, True])
    def test_mints_pinned_token(self, mint_settings, private: bool, gateway_config: AIGatewayConfig | None) -> None:
        with patch.object(internal_requests if gateway_config is not None else requests, "post") as post:
            post.return_value = self._response(201, {"token": "phe_abc", "capture_mode": "none"})
            token: str | None
            if private:
                token = mint_private_gateway_token(team_id=123, expires_in_seconds=600, gateway_config=gateway_config)
            else:
                token = mint_scoped_token(ai_product="signals_scout", team_id=123, gateway_config=gateway_config)
            assert token == "phe_abc"
        _, kwargs = post.call_args
        expected_url = gateway_config.url.rstrip("/") if gateway_config else "https://ai-gateway.dev.posthog.dev/v1"
        expected_key = gateway_config.api_key if gateway_config else "phs_test_mint"
        assert post.call_args[0][0] == f"{expected_url}/tokens"
        assert kwargs["json"] == {
            "cap_usd": "30",
            "ttl_seconds": 600 if private else 14400,
            "product": "signals_scout",
            "obo": "123",
            **({"capture_mode": "none"} if private else {}),
        }
        assert kwargs["headers"] == {"Authorization": f"Bearer {expected_key}"}
        assert kwargs["timeout"] == 3

    @pytest.mark.parametrize("capture_mode", [None, "default", False])
    def test_private_mint_revokes_an_unacknowledged_token(
        self, mint_settings, capture_mode: object, gateway_config: AIGatewayConfig | None
    ) -> None:
        mint_settings.SANDBOX_AI_GATEWAY_WORKER_URL = "http://localhost:18080"
        with patch.object(internal_requests if gateway_config is not None else requests, "post") as post:
            post.side_effect = [
                self._response(201, {"token": "phe_ordinary", "capture_mode": capture_mode}),
                self._response(200, {"revoked": True}),
            ]
            assert (
                mint_scoped_token(
                    ai_product="signals_scout", team_id=123, capture_mode="none", gateway_config=gateway_config
                )
                is None
            )
        assert post.call_count == 2
        expected_url = gateway_config.url.rstrip("/") if gateway_config else "http://localhost:18080/v1"
        expected_key = gateway_config.api_key if gateway_config else "phs_test_mint"
        assert post.call_args_list[0].args == (f"{expected_url}/tokens",)
        assert post.call_args.args == (f"{expected_url}/tokens/revoke",)
        assert post.call_args.kwargs["json"] == {"token": "phe_ordinary"}
        assert post.call_args.kwargs["headers"] == {"Authorization": f"Bearer {expected_key}"}

    @pytest.mark.parametrize("status_code", [200, 403, 503])
    def test_revocation_reports_failure_without_token_details(
        self, mint_settings, status_code: int, gateway_config: AIGatewayConfig | None
    ) -> None:
        with (
            patch.object(internal_requests if gateway_config is not None else requests, "post") as post,
            patch("products.tasks.backend.temporal.process_task.ai_gateway_token.time.sleep"),
        ):
            post.return_value = self._response(status_code, {"revoked": status_code == 200})
            if status_code == 200:
                revoke_private_gateway_token("phe_private", gateway_config=gateway_config)
            else:
                with pytest.raises(
                    GatewayNotConfiguredError, match="^The private AI gateway credential could not be revoked$"
                ):
                    revoke_private_gateway_token("phe_private", gateway_config=gateway_config)
        expected_url = gateway_config.url.rstrip("/") if gateway_config else "https://ai-gateway.dev.posthog.dev/v1"
        expected_key = gateway_config.api_key if gateway_config else "phs_test_mint"
        assert post.call_args.args == (f"{expected_url}/tokens/revoke",)
        assert post.call_args.kwargs["headers"] == {"Authorization": f"Bearer {expected_key}"}
        assert post.call_args.kwargs["json"] == {"token": "phe_private"}
        assert post.call_args.kwargs["allow_redirects"] is False

    def test_service_token_requests_bypass_environment_proxy(
        self, gateway_config: AIGatewayConfig | None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        proxy = "http://proxy.example.com:3128"
        for variable in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            monkeypatch.setenv(variable, proxy)
        for variable in ("NO_PROXY", "no_proxy"):
            monkeypatch.delenv(variable, raising=False)
        minted = requests.Response()
        minted.status_code = 201
        minted._content = b'{"token": "phe_test_private", "capture_mode": "none"}'
        revoked = requests.Response()
        revoked.status_code = 200
        revoked._content = b'{"revoked": true}'
        with patch("requests.adapters.HTTPAdapter.send", side_effect=[minted, revoked]) as send:
            token = mint_private_gateway_token(team_id=123, gateway_config=gateway_config)
            revoke_private_gateway_token(token, gateway_config=gateway_config)

        assert send.call_count == 2
        for call in send.call_args_list:
            proxies = call.kwargs["proxies"]
            if gateway_config is not None:
                assert not proxies
            else:
                assert proxies["https"] == proxy

    def test_review_hog_mint_carries_the_model_pin(self, mint_settings):
        with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
            post.return_value = self._response(201, {"token": "phe_abc"})
            assert mint_scoped_token(ai_product="review_hog", team_id=2) == "phe_abc"
        body = post.call_args.kwargs["json"]
        assert body["product"] == "review_hog"
        assert body["allowed_models"] == product_pin("review_hog")
        assert {"claude-haiku-4-5", "claude-opus-5-5", "gpt-6.1-terra"} <= set(body["allowed_models"])

    def test_onboarding_mint_carries_the_legacy_model_pin(self, mint_settings):
        with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
            post.return_value = self._response(201, {"token": "phe_abc"})
            assert mint_scoped_token(ai_product="onboarding", team_id=2) == "phe_abc"
        body = post.call_args.kwargs["json"]
        assert body["product"] == "onboarding"
        assert body["allowed_models"] == ["claude-sonnet-5", "claude-opus-4-8"]

    def test_conversations_mint_carries_the_legacy_model_pin(self, mint_settings):
        with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
            post.return_value = self._response(201, {"token": "phe_abc"})
            assert mint_scoped_token(ai_product="conversations", team_id=2) == "phe_abc"
        body = post.call_args.kwargs["json"]
        assert body["product"] == "conversations"
        assert body["allowed_models"] == ["claude-haiku-4-5", "claude-sonnet-4-6", "claude-sonnet-5"]

    def test_limit_tier_is_sent_only_when_given(self, mint_settings):
        with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
            post.return_value = self._response(201, {"token": "phe_abc"})
            mint_scoped_token(ai_product="posthog_code", team_id=123, limit_tier="power")
            assert post.call_args.kwargs["json"]["limit_tier"] == "power"
            mint_scoped_token(ai_product="signals_scout", team_id=123)
            assert "limit_tier" not in post.call_args.kwargs["json"]

    def test_non_pinned_products_send_no_allowed_models(self, mint_settings):
        with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
            post.return_value = self._response(201, {"token": "phe_abc"})
            mint_scoped_token(ai_product="signals_scout", team_id=123)
        assert "allowed_models" not in post.call_args.kwargs["json"]

    def test_retries_mint_rate_limit_then_succeeds(self, mint_settings):
        with (
            patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post,
            patch("products.tasks.backend.temporal.process_task.ai_gateway_token.time.sleep") as sleep,
        ):
            post.side_effect = [self._response(429), self._response(201, {"token": "phe_abc"})]
            assert mint_scoped_token(ai_product="signals_scout", team_id=123) == "phe_abc"
        assert sleep.called

    def test_accepts_200_and_201(self, mint_settings):
        """The gateway mints with 201 Created; accepting only 200 turned every
        successful mint into a silent Python-gateway fallback."""
        for code in (200, 201):
            with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
                post.return_value = self._response(code, {"token": "phe_abc"})
                assert mint_scoped_token(ai_product="signals_scout", team_id=123) == "phe_abc"

    def test_gives_up_after_retries(self, mint_settings):
        with (
            patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post,
            patch("products.tasks.backend.temporal.process_task.ai_gateway_token.time.sleep"),
        ):
            post.return_value = self._response(503)
            assert mint_scoped_token(ai_product="signals_scout", team_id=123) is None
        assert post.call_count == 2

    def test_does_not_retry_a_credential_rejection(self, mint_settings):
        with (
            patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post,
            patch("products.tasks.backend.temporal.process_task.ai_gateway_token.time.sleep"),
        ):
            post.return_value = self._response(401)
            assert mint_scoped_token(ai_product="signals_scout", team_id=123) is None
        assert post.call_count == 1

    def test_no_mint_key_mints_nothing(self, mint_settings):
        mint_settings.SANDBOX_AI_GATEWAY_MINT_KEY = None
        with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
            assert mint_scoped_token(ai_product="signals_scout", team_id=123) is None
        post.assert_not_called()

    def test_non_json_200_degrades_instead_of_raising(self, mint_settings):
        response = MagicMock()
        response.status_code = 200
        response.json.side_effect = ValueError("not json")
        response.text = "<html>proxy error</html>"
        with (
            patch(
                "products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post",
                return_value=response,
            ),
            patch("products.tasks.backend.temporal.process_task.ai_gateway_token.time.sleep"),
        ):
            assert mint_scoped_token(ai_product="signals_scout", team_id=123) is None

    def test_ttl_derives_from_run_cap_when_unset(self, mint_settings):
        mint_settings.SANDBOX_AI_GATEWAY_TOKEN_TTL_SECONDS = 0
        mint_settings.TASKS_MAX_RUN_DURATION_SECONDS = 3 * 60 * 60
        mint_settings.TASKS_INTERACTIVE_SIGNALS_MAX_RUN_DURATION_SECONDS = 6 * 60 * 60
        with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
            post.return_value = self._response(201, {"token": "phe_abc"})
            assert mint_scoped_token(ai_product="signals_scout", team_id=123) == "phe_abc"
        # A background product is hard-capped at the shorter ceiling, so the longer one must
        # not widen its token's window.
        assert post.call_args.kwargs["json"]["ttl_seconds"] == 3 * 60 * 60 + 3600

    def test_ttl_covers_the_interactive_ceiling_for_interactive_products(self, mint_settings):
        mint_settings.SANDBOX_AI_GATEWAY_TOKEN_TTL_SECONDS = 0
        mint_settings.TASKS_MAX_RUN_DURATION_SECONDS = 3 * 60 * 60
        mint_settings.TASKS_INTERACTIVE_SIGNALS_MAX_RUN_DURATION_SECONDS = 6 * 60 * 60
        with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
            post.return_value = self._response(201, {"token": "phe_abc"})
            assert mint_scoped_token(ai_product="signals_inbox", team_id=123) == "phe_abc"
        assert post.call_args.kwargs["json"]["ttl_seconds"] == 6 * 60 * 60 + 3600

    # Zero means no wall-clock ceiling, so the token must not shrink onto the background derivation.
    def test_ttl_clamps_to_gateway_max_when_the_interactive_ceiling_is_disabled(self, mint_settings):
        mint_settings.SANDBOX_AI_GATEWAY_TOKEN_TTL_SECONDS = 0
        mint_settings.TASKS_MAX_RUN_DURATION_SECONDS = 3 * 60 * 60
        mint_settings.TASKS_INTERACTIVE_SIGNALS_MAX_RUN_DURATION_SECONDS = 0
        with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
            post.return_value = self._response(201, {"token": "phe_abc"})
            assert mint_scoped_token(ai_product="signals_chat", team_id=123) == "phe_abc"
        assert post.call_args.kwargs["json"]["ttl_seconds"] == 86400

    def test_ttl_clamps_to_gateway_max_when_run_cap_disabled(self, mint_settings):
        mint_settings.SANDBOX_AI_GATEWAY_TOKEN_TTL_SECONDS = 0
        mint_settings.TASKS_MAX_RUN_DURATION_SECONDS = 0
        mint_settings.TASKS_INTERACTIVE_SIGNALS_MAX_RUN_DURATION_SECONDS = 0
        with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
            post.return_value = self._response(201, {"token": "phe_abc"})
            assert mint_scoped_token(ai_product="signals_scout", team_id=123) == "phe_abc"
        assert post.call_args.kwargs["json"]["ttl_seconds"] == 86400


DEV_TOKEN = "phe_dev_mode_token"


class TestDevModeTokenPassThrough:
    def _response(self) -> MagicMock:
        response = MagicMock()
        response.status_code = 201
        response.json.return_value = {"token": "phe_minted", "capture_mode": "none"}
        return response

    @pytest.mark.parametrize("debug", [True, False])
    @pytest.mark.parametrize("dev_token", [DEV_TOKEN, None])
    @pytest.mark.parametrize("mint_key", ["phs_test_mint", None])
    def test_mint_resolves_the_dev_token_mint_key_and_debug(self, mint_settings, debug, dev_token, mint_key) -> None:
        mint_settings.DEBUG = debug
        mint_settings.SANDBOX_AI_GATEWAY_DEV_TOKEN = dev_token
        mint_settings.SANDBOX_AI_GATEWAY_MINT_KEY = mint_key
        with patch.object(requests, "post", return_value=self._response()) as post:
            if dev_token and not debug:
                with pytest.raises(ImproperlyConfigured, match="only works with DEBUG on"):
                    mint_scoped_token(ai_product="signals_scout", team_id=123, capture_mode="none")
                expected_token = None
            else:
                token = mint_scoped_token(ai_product="signals_scout", team_id=123, capture_mode="none")
                expected_token = dev_token or ("phe_minted" if mint_key else None)
                assert token == expected_token
        assert post.called == (expected_token == "phe_minted")

    def test_a_dev_token_without_the_phe_prefix_is_refused(self, mint_settings) -> None:
        mint_settings.DEBUG = True
        mint_settings.SANDBOX_AI_GATEWAY_DEV_TOKEN = "phs_not_a_dev_token"
        with patch.object(requests, "post") as post, pytest.raises(ImproperlyConfigured, match="phe_"):
            mint_scoped_token(ai_product="signals_scout", team_id=123)
        post.assert_not_called()

    @pytest.mark.parametrize("debug", [True, False])
    def test_the_dev_token_is_never_revoked(self, mint_settings, debug) -> None:
        mint_settings.DEBUG = debug
        mint_settings.SANDBOX_AI_GATEWAY_DEV_TOKEN = DEV_TOKEN
        with patch.object(requests, "post") as post:
            if debug:
                revoke_private_gateway_token(DEV_TOKEN)
            else:
                with pytest.raises(ImproperlyConfigured, match="only works with DEBUG on"):
                    revoke_private_gateway_token(DEV_TOKEN)
        post.assert_not_called()

    @pytest.mark.parametrize("debug", [True, False])
    def test_env_vars_route_a_run_on_the_dev_token_alone(self, mint_settings, debug) -> None:
        mint_settings.DEBUG = debug
        mint_settings.SANDBOX_AI_GATEWAY_DEV_TOKEN = DEV_TOKEN
        mint_settings.SANDBOX_AI_GATEWAY_MINT_KEY = None
        with patch.object(requests, "post") as post:
            if debug:
                env = ai_gateway_env_vars(team_id=123, origin_product="signals_scout", ai_stage="scout")
                assert env["AI_GATEWAY_TOKEN"] == DEV_TOKEN
            else:
                with pytest.raises(ProcessTaskFatalError, match="only works with DEBUG on"):
                    utils.run_gateway_env_vars(MagicMock(team_id=123, run_id="run"), MagicMock())
        post.assert_not_called()


class TestAiGatewayEnvVars:
    @time_machine.travel("2026-09-23T12:00:00Z", tick=False)
    def test_routed_run_gets_url_products_and_token(self, mint_settings):
        with patch(
            "products.tasks.backend.temporal.process_task.utils.mint_scoped_token",
            return_value="phe_abc",
        ) as mint:
            env = ai_gateway_env_vars(team_id=123, origin_product="signals_scout", ai_stage="scout:logs")
        assert env == {
            "AI_GATEWAY_URL": "https://ai-gateway.dev.posthog.dev",
            "AI_GATEWAY_PRODUCTS": "signals_scout,signals_research",
            "AI_GATEWAY_TOKEN": "phe_abc",
            "AI_GATEWAY_TOKEN_CAP_USD": "30",
            "AI_GATEWAY_PRODUCT": "signals_scout",
            "AI_GATEWAY_AI_STAGE": "scout:logs",
        }
        mint.assert_called_once_with(**_mint_call("signals_scout", team_id=123, user=None))

    @pytest.mark.parametrize(
        "products,origin_product,ai_stage",
        [
            ("signals_scout,signals_research", "workflow", None),
            ("signals", "signal_report", None),
            ("signals,signals_chat", "signals_chat", None),
        ],
    )
    def test_unroutable_run_fails_without_minting(self, mint_settings, products, origin_product, ai_stage):
        mint_settings.SANDBOX_AI_GATEWAY_PRODUCTS = products
        with (
            patch("products.tasks.backend.temporal.process_task.utils.mint_scoped_token") as mint,
            pytest.raises(ProcessTaskFatalError, match="isn't configured"),
        ):
            ai_gateway_env_vars(team_id=123, origin_product=origin_product, ai_stage=ai_stage)
        mint.assert_not_called()

    @pytest.mark.parametrize(
        "origin, state, product",
        [
            ("workflow", None, "workflows"),
            ("signal_report", {"ai_stage": "inbox", "billing_product": "posthog_ai"}, "posthog_ai"),
            ("signal_report", {"billing_product": "posthog_ai"}, "posthog_ai"),
            ("signals_scout", {"billing_product": "posthog_ai"}, "posthog_ai"),
        ],
    )
    @pytest.mark.parametrize("over_quota", [False, True])
    def test_user_billed_run_uses_its_credit_bucket(self, mint_settings, origin, state, product, over_quota):
        mint_settings.SANDBOX_AI_GATEWAY_PRODUCTS = product
        runtime = "pi" if origin == "signals_scout" else None
        with (
            patch(
                "products.tasks.backend.temporal.process_task.utils.mint_scoped_token", return_value="phe_abc"
            ) as mint,
            patch(
                "products.tasks.backend.temporal.process_task.ai_gateway_token._team_credit_refusal",
                return_value="ai_credits_exhausted" if over_quota else None,
            ) as quota,
        ):
            if over_quota:
                with pytest.raises(GatewayTokenUnavailableError, match="used its monthly PostHog AI credits"):
                    ai_gateway_env_vars(team_id=123, origin_product=origin, state=state, runtime=runtime, internal=True)
                mint.assert_not_called()
            else:
                env = ai_gateway_env_vars(
                    team_id=123, origin_product=origin, state=state, runtime=runtime, internal=True
                )
                assert env["AI_GATEWAY_TOKEN"] == "phe_abc"
                assert env["AI_GATEWAY_PRODUCT"] == product
                mint.assert_called_once_with(**_mint_call(product, team_id=123, user=None))
            quota.assert_called_once_with(123, "ai_credits")

    # The agent trusts these as the worker's word, so the API must refuse a run-supplied value.
    def test_reserved_keys_cover_the_pinned_product_env(self):
        assert "AI_GATEWAY_PRODUCT" in RESERVED_SANDBOX_ENVIRONMENT_VARIABLE_KEYS
        assert "AI_GATEWAY_AI_STAGE" in RESERVED_SANDBOX_ENVIRONMENT_VARIABLE_KEYS
        assert "AI_GATEWAY_TOKEN_CAP_USD" in RESERVED_SANDBOX_ENVIRONMENT_VARIABLE_KEYS

    def test_skill_qualified_allowlist_still_mints(self, mint_settings):
        """The D4-D6 batched scout flips route by skill-qualified entries alone; a mint
        gate that only honors plain product entries would silently no-op every batch."""
        mint_settings.SANDBOX_AI_GATEWAY_PRODUCTS = "signals_scout:web-analytics"
        with patch(
            "products.tasks.backend.temporal.process_task.utils.mint_scoped_token",
            return_value="phe_abc",
        ) as mint:
            env = ai_gateway_env_vars(team_id=123, origin_product="signals_scout", ai_stage="scout:web-analytics")
        assert env["AI_GATEWAY_TOKEN"] == "phe_abc"
        mint.assert_called_once_with(**_mint_call("signals_scout", team_id=123, user=None))

    def test_mint_failure_fails_the_attempt_for_a_retry(self, mint_settings):
        with (
            patch(
                "products.tasks.backend.temporal.process_task.utils.mint_scoped_token",
                return_value=None,
            ),
            pytest.raises(ProcessTaskTransientError, match="mint_failed"),
        ):
            ai_gateway_env_vars(team_id=123, origin_product="signals_scout", ai_stage="scout")


class TestInteractiveProductSet:
    # A third stamped stage would take the longer run ceiling and a token from the shorter one.
    def test_interactive_products_are_exactly_the_stamped_stages(self):
        assert INTERACTIVE_MINTABLE_PRODUCTS == {
            f"signals_{stage}" for stage in INTERACTIVE_SIGNALS_AI_STAGE_BY_ORIGIN.values()
        }

    def test_interactive_products_are_mintable(self):
        assert INTERACTIVE_MINTABLE_PRODUCTS <= MINTABLE_PRODUCTS


class TestMintableGate:
    """Mint scope needs server-side provenance: `internal` and some origin_product
    values are API-settable, so a routed-but-unmintable product must never mint."""

    @pytest.mark.parametrize(
        "origin_product,mints",
        [
            ("business_knowledge", True),
            ("context_layer", True),
            ("knowledge_writer", True),
            ("task_analysis", True),
            ("image_builder", False),
            ("user_created", False),
            (None, False),
        ],
    )
    def test_background_agents_mints_only_for_reserved_origins(self, mint_settings, origin_product, mints):
        mint_settings.SANDBOX_AI_GATEWAY_PRODUCTS = "background_agents"
        with patch(
            "products.tasks.backend.temporal.process_task.utils.mint_scoped_token", return_value="phe_abc"
        ) as mint:
            if mints:
                env = ai_gateway_env_vars(team_id=123, origin_product=origin_product, internal=True)
                assert env["AI_GATEWAY_PRODUCT"] == "background_agents"
                mint.assert_called_once_with(**_mint_call("background_agents", team_id=123, user=None))
            else:
                with pytest.raises(GatewayTokenUnavailableError, match="no_background_agents_provenance"):
                    ai_gateway_env_vars(team_id=123, origin_product=origin_product, internal=True)
                mint.assert_not_called()

    def test_routed_review_hog_mints(self, mint_settings):
        mint_settings.SANDBOX_AI_GATEWAY_PRODUCTS = "review_hog"
        with patch(
            "products.tasks.backend.temporal.process_task.utils.mint_scoped_token",
            return_value="phe_abc",
        ) as mint:
            env = ai_gateway_env_vars(team_id=2, origin_product="review_hog", ai_stage="validation-c1", internal=True)
        assert env["AI_GATEWAY_TOKEN"] == "phe_abc"
        mint.assert_called_once_with(**_mint_call("review_hog", team_id=2, user=None))

    def test_routed_wizard_run_mints_onboarding(self, mint_settings):
        mint_settings.SANDBOX_AI_GATEWAY_PRODUCTS = "onboarding"
        with patch(
            "products.tasks.backend.temporal.process_task.utils.mint_scoped_token",
            return_value="phe_abc",
        ) as mint:
            env = ai_gateway_env_vars(
                team_id=2, origin_product="onboarding", ai_stage="wizard_pr_agent", model="claude-sonnet-5"
            )
        assert env["AI_GATEWAY_PRODUCT"] == "onboarding"
        mint.assert_called_once_with(**_mint_call("onboarding", team_id=2, user=None))

    def test_non_internal_review_hog_does_not_mint(self, mint_settings):
        mint_settings.SANDBOX_AI_GATEWAY_PRODUCTS = "review_hog"
        # Resolves to posthog_code, which is unrouted here.
        with (
            patch("products.tasks.backend.temporal.process_task.utils.mint_scoped_token") as mint,
            pytest.raises(ProcessTaskFatalError, match="isn't configured"),
        ):
            ai_gateway_env_vars(team_id=2, origin_product="review_hog", ai_stage="validation-c1", internal=False)
        mint.assert_not_called()

    @pytest.mark.parametrize("origin_product,ai_stage", sorted(INTERACTIVE_SIGNALS_AI_STAGE_BY_ORIGIN.items()))
    # Reads the stage from the map create_run stamps, so a rename fails here instead of
    # resolving bare `signals`.
    def test_stamped_interactive_stages_mint_their_own_product(self, mint_settings, origin_product, ai_stage):
        expected_product = f"signals_{ai_stage}"
        mint_settings.SANDBOX_AI_GATEWAY_PRODUCTS = expected_product
        with patch(
            "products.tasks.backend.temporal.process_task.utils.mint_scoped_token",
            return_value="phe_abc",
        ) as mint:
            env = ai_gateway_env_vars(team_id=123, origin_product=origin_product, ai_stage=ai_stage)
        assert env["AI_GATEWAY_PRODUCT"] == expected_product
        mint.assert_called_once_with(**_mint_call(expected_product, team_id=123, user=None))

    def test_suggestions_stage_mints_its_own_product(self, mint_settings):
        mint_settings.SANDBOX_AI_GATEWAY_PRODUCTS = "signals_scout_suggestions"
        with patch(
            "products.tasks.backend.temporal.process_task.utils.mint_scoped_token",
            return_value="phe_abc",
        ) as mint:
            env = ai_gateway_env_vars(team_id=123, origin_product="scout_suggestions", ai_stage=SUGGESTIONS_AI_STAGE)
        assert env["AI_GATEWAY_PRODUCT"] == "signals_scout_suggestions"
        mint.assert_called_once_with(**_mint_call("signals_scout_suggestions", team_id=123, user=None))


class TestProvisioningBoundaries:
    """Every provisioning path derives its gateway env through run_gateway_env_vars,
    so no path can drop the team, origin, stage, internal, or acting-identity context
    minting depends on. These pin the one derivation and each path's use of it."""

    def _ctx(self):
        ctx = MagicMock()
        ctx.run_id = "00000000-0000-4000-8000-000000000007"
        ctx.team_id = 7
        ctx.origin_product = "signals_scout"
        ctx.state = {"ai_stage": "scout:logs"}
        ctx.distinct_id = "user-1"
        ctx.sandbox_environment_id = None
        ctx.model = "claude-sonnet-5"
        ctx.task_runtime = "acp"
        return ctx

    def _task(self, profile=None):
        task = MagicMock()
        task.internal = True
        task.stored_profile = profile
        return task

    @pytest.mark.django_db
    @pytest.mark.parametrize("runtime", ["acp", "pi"])
    @pytest.mark.parametrize("failure", [None, RuntimeError("mint unavailable")])
    def test_trial_provisioning_retry_does_not_invent_missing_usage(
        self,
        mint_settings: Settings,
        test_task_run: TaskRun,
        failure: RuntimeError | None,
        runtime: str,
    ) -> None:
        task = test_task_run.task
        task.origin_product = "signals_scout" if runtime == "pi" else "signal_report"
        task.runtime = runtime
        task.internal = True
        task.signal_report = SignalReport.objects.create(team=task.team, triggering_signal_id=uuid4())
        task.save()
        with patch("products.signals.backend.trial.policy.posthoganalytics.feature_enabled", return_value=True):
            assert task.created_by_id is not None
            grant_id = claim_trial(team=task.team, user_id=task.created_by_id)
            model = "deepseek-ai/deepseek-v4.1-flash-1017-fast" if runtime == "pi" else "claude-sonnet-5"
            task.runs.update(status=TaskRun.Status.COMPLETED)
            run = task.create_run(extra_state={"ai_stage": "scout" if runtime == "pi" else "research", "model": model})
            if runtime == "pi":
                scout_run = SignalScoutRun.objects.for_team(task.team_id).create(
                    team=task.team, task_run=run, skill_name="signals-scout-first-report", skill_version=1
                )
                record_task_spend(
                    team_id=task.team_id, run_id=str(run.id), stage="scout", scout_run_id=str(scout_run.id)
                )
            ctx = self._ctx()
            ctx.task_runtime, ctx.model = runtime, model
            ctx.run_id, ctx.team_id, ctx.origin_product, ctx.state = (
                str(run.id),
                run.team_id,
                task.origin_product,
                run.state,
            )
            with patch.object(utils, "mint_scoped_token", side_effect=[failure, "synthetic-token"]):
                with pytest.raises(ProcessTaskTransientError):
                    utils.run_gateway_env_vars(ctx, task)
                env = utils.run_gateway_env_vars(ctx, task)
                assert env["AI_GATEWAY_TOKEN"] == "synthetic-token"
                assert env["AI_GATEWAY_PRODUCT"] == ("signals_scout" if runtime == "pi" else "signals_research")
        run.refresh_from_db()
        assert not run.state.get("token_cost_incomplete")
        assert trial_incomplete_sources(team=task.team, grant_id=grant_id) == 0
        spend = SignalSpend.objects.for_team(task.team_id).get(task_run_id=run.id)
        assert spend.trial_grant_id == grant_id
        assert spend.billing_exempt

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "task_runtime,tokens,initializes_cost",
        [
            ("acp", ("phe_abc",), True),
            ("pi", ("phe_abc",), True),
            ("acp", (None,), False),
            ("acp", ("phe_abc", None, "phe_abc"), True),
            ("acp", (None, "phe_abc"), True),
            ("acp", (RuntimeError("routing failed"), "phe_abc"), True),
        ],
    )
    def test_gateway_cost_tracks_routing_across_provisioning_attempts(
        self,
        mint_settings: Settings,
        test_task_run: TaskRun,
        task_runtime: str,
        tokens: tuple[str | None | RuntimeError, ...],
        initializes_cost: bool,
    ) -> None:
        ctx = self._ctx()
        ctx.run_id = str(test_task_run.id)
        ctx.team_id = test_task_run.team_id
        ctx.task_runtime = task_runtime
        with patch.object(utils, "mint_scoped_token", side_effect=tokens):
            for token in tokens:
                if isinstance(token, str):
                    assert utils.run_gateway_env_vars(ctx, self._task())["AI_GATEWAY_TOKEN"] == token
                else:
                    with pytest.raises(ProcessTaskTransientError, match="mint_failed"):
                        utils.run_gateway_env_vars(ctx, self._task())
        test_task_run.refresh_from_db()
        assert ("token_cost" in test_task_run.state) is initializes_cost
        assert ("unprocessed_request_ids" in test_task_run.state) is initializes_cost
        assert "token_cost_incomplete" not in test_task_run.state

    @pytest.mark.parametrize(
        "profile,profile_billing_product",
        [(None, None), (get_task_profile("business_knowledge"), "background_agents")],
    )
    def test_run_gateway_env_vars_maps_the_full_context(self, mint_settings, profile, profile_billing_product):
        from products.tasks.backend.temporal.process_task import utils

        with (
            patch.object(utils, "ai_gateway_env_vars", return_value={"AI_GATEWAY_TOKEN": "phe"}) as env,
            patch.object(utils, "record_gateway_routing"),
        ):
            out = utils.run_gateway_env_vars(self._ctx(), self._task(profile))
        assert out == {"AI_GATEWAY_TOKEN": "phe"}
        env.assert_called_once_with(
            team_id=7,
            origin_product="signals_scout",
            ai_stage="scout:logs",
            internal=True,
            distinct_id="user-1",
            state={"ai_stage": "scout:logs"},
            model="claude-sonnet-5",
            runtime="acp",
            prior_slack_run=False,
            profile_billing_product=profile_billing_product,
            run_id=str(self._ctx().run_id),
        )

    def test_non_slack_origin_skips_the_prior_run_lookup(self, mint_settings):
        from products.tasks.backend.temporal.process_task import utils

        with (
            patch("products.tasks.backend.models.TaskRun.objects") as runs,
            patch.object(utils, "mint_scoped_token", return_value="phe"),
            patch.object(utils, "record_gateway_routing"),
        ):
            utils.run_gateway_env_vars(self._ctx(), self._task())
        runs.filter.assert_not_called()

    def test_slack_run_without_its_own_stamp_looks_for_an_earlier_one(self, mint_settings):
        from products.tasks.backend.temporal.process_task import utils

        ctx = self._ctx()
        ctx.origin_product = "slack"
        ctx.state = {"run_source": "manual"}
        with (
            patch("products.tasks.backend.models.TaskRun.objects") as runs,
            patch.object(utils, "record_gateway_routing"),
        ):
            runs.filter.return_value.exists.return_value = True
            with patch.object(utils, "ai_gateway_env_vars", return_value={"AI_GATEWAY_TOKEN": "phe"}) as env:
                utils.run_gateway_env_vars(ctx, self._task())
        assert env.call_args.kwargs["prior_slack_run"] is True

    @pytest.mark.django_db
    @pytest.mark.parametrize("access_field", ["claude_model_access", "codex_model_access"])
    def test_subscription_run_does_not_mint_gateway_credentials(
        self, mint_settings: Settings, test_task_run: TaskRun, access_field: str
    ) -> None:
        ctx = self._ctx()
        ctx.run_id = str(test_task_run.id)
        ctx.team_id = test_task_run.team_id
        setattr(ctx, access_field, "own-subscription")
        with patch.object(utils, "mint_scoped_token") as mint:
            assert utils.run_gateway_env_vars(ctx, self._task()) == {}
        mint.assert_not_called()
        test_task_run.refresh_from_db()
        assert test_task_run.state["token_cost_incomplete"] is True

    @pytest.mark.parametrize("origin_product", ["signals_scout", "user_created"])
    @pytest.mark.parametrize(
        "origin_key",
        [
            "scout-trial:11111111-1111-1111-1111-111111111111",
            "scout-trial-judge:11111111-1111-1111-1111-111111111111:22222222-2222-2222-2222-222222222222",
            "ordinary",
        ],
    )
    @override_settings(
        SCOUT_LIVE_TRIALS_PRIVATE_CAPTURE=True,
    )
    def test_private_gateway_requires_the_server_task_origin(
        self, mint_settings: Settings, origin_product: str, origin_key: str
    ) -> None:
        ctx = self._ctx()
        ctx.state["scout_trial"] = {"id": "caller-supplied"}
        task = Task(origin_product=origin_product, origin_key=origin_key)

        with (
            patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post,
            patch.object(utils, "ai_gateway_env_vars", return_value={"AI_GATEWAY_TOKEN": "phe"}) as ordinary_route,
            patch.object(utils, "record_gateway_routing") as record_routing,
        ):
            post.return_value.status_code = 201
            post.return_value.json.return_value = {"token": "phe_private", "capture_mode": "none"}
            out = utils.run_gateway_env_vars(ctx, task)

        if task.is_scout_experiment:
            assert out == {
                "AI_GATEWAY_URL": mint_settings.SANDBOX_AI_GATEWAY_URL,
                "AI_GATEWAY_PRODUCTS": "signals_scout",
                "AI_GATEWAY_TOKEN": "phe_private",
                "AI_GATEWAY_TOKEN_CAP_USD": "30",
                "AI_GATEWAY_PRODUCT": "signals_scout",
                "AI_GATEWAY_AI_STAGE": "scout:logs",
            }
            ordinary_route.assert_not_called()
            assert post.call_args.kwargs["json"]["capture_mode"] == "none"
            assert post.call_args.kwargs["json"]["obo"] == str(ctx.team_id)
            assert post.call_args.kwargs["json"]["user"] == ctx.distinct_id
            assert post.call_args.kwargs["json"]["run"] == ctx.run_id
            record_routing.assert_called_once_with(run_id=ctx.run_id, team_id=ctx.team_id, uses_gateway=True)
        else:
            assert out == {"AI_GATEWAY_TOKEN": "phe"}
            ordinary_route.assert_called_once()
            post.assert_not_called()
            record_routing.assert_called_once_with(run_id=ctx.run_id, team_id=ctx.team_id, uses_gateway=True)

    @pytest.mark.parametrize(
        "claude_access,codex_access,runtime,origin",
        [
            ("own-subscription", "posthog-gateway", "acp", "signals_scout"),
            ("posthog-gateway", "own-subscription", "acp", "signals_scout"),
            ("posthog-gateway", "posthog-gateway", "pi", "signal_report"),
        ],
    )
    def test_trial_execution_refusal_is_expected(
        self, claude_access: str, codex_access: str, runtime: str, origin: str
    ) -> None:
        ctx = self._ctx()
        ctx.origin_product = origin
        ctx.state = {"self_driving_funding": {"funding": "trial"}}
        ctx.claude_model_access, ctx.codex_model_access, ctx.task_runtime = claude_access, codex_access, runtime
        with pytest.raises(TrialExecutionRefused, match="PostHog AI gateway") as error:
            utils.run_gateway_env_vars(ctx, self._task())
        assert is_expected_activity_failure(error.value)

    @pytest.mark.parametrize(
        ("private_capture", "claude_model_access", "codex_model_access", "runtime"),
        [
            (False, "posthog-gateway", "posthog-gateway", "acp"),
            (True, "own-subscription", "posthog-gateway", "acp"),
            (True, "posthog-gateway", "own-subscription", "acp"),
            (True, "posthog-gateway", "posthog-gateway", "pi"),
        ],
    )
    def test_trial_cannot_fall_back_to_an_ordinary_gateway(
        self,
        mint_settings: Settings,
        private_capture: bool,
        claude_model_access: str,
        codex_model_access: str,
        runtime: str,
    ) -> None:
        ctx = self._ctx()
        ctx.claude_model_access = claude_model_access
        ctx.codex_model_access = codex_model_access
        ctx.task_runtime = runtime
        task = Task(origin_product="signals_scout", origin_key="scout-trial:11111111-1111-1111-1111-111111111111")

        with (
            override_settings(SCOUT_LIVE_TRIALS_PRIVATE_CAPTURE=private_capture),
            patch.object(utils, "ai_gateway_env_vars") as ordinary_route,
        ):
            with pytest.raises(GatewayNotConfiguredError):
                utils.run_gateway_env_vars(ctx, task)
        ordinary_route.assert_not_called()

    @pytest.mark.parametrize("mint_response", [{}, {"capture_mode": "none"}])
    @override_settings(SCOUT_LIVE_TRIALS_PRIVATE_CAPTURE=True)
    def test_trial_mint_failure_never_returns_fallback_environment(
        self, mint_settings: Settings, mint_response: dict[str, str]
    ) -> None:
        task = Task(origin_product="signals_scout", origin_key="scout-trial:11111111-1111-1111-1111-111111111111")
        with (
            patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post,
            patch("products.tasks.backend.temporal.process_task.ai_gateway_token.time.sleep"),
            patch.object(utils, "record_gateway_routing") as record_routing,
        ):
            post.return_value.status_code = 201
            post.return_value.json.return_value = mint_response
            with pytest.raises(GatewayNotConfiguredError, match="private AI gateway credential"):
                utils.run_gateway_env_vars(self._ctx(), task)
        record_routing.assert_not_called()

    @pytest.mark.parametrize(
        "minted_family,stamps",
        [
            ({}, {"ai_gateway_product": "slack_app"}),
            (
                {"_AI_GATEWAY_FAMILY_MODELS": '["gpt-6.3-sol"]'},
                {"ai_gateway_product": "slack_app", "ai_gateway_family_models": ["gpt-6.3-sol"]},
            ),
        ],
        ids=["catalog_models_only", "with_family_versions"],
    )
    def test_pinned_mint_is_stamped_on_the_run(self, mint_settings, minted_family, stamps):
        env = {"AI_GATEWAY_TOKEN": "phe", "AI_GATEWAY_PRODUCT": "slack_app", **minted_family}
        with (
            patch.object(utils, "ai_gateway_env_vars", return_value=env),
            patch.object(utils, "record_gateway_routing"),
            patch("products.tasks.backend.models.TaskRun.update_state_atomic") as update,
        ):
            sandbox_env = utils.run_gateway_env_vars(self._ctx(), self._task())
        update.assert_called_once_with("00000000-0000-4000-8000-000000000007", updates=stamps)
        assert "_AI_GATEWAY_FAMILY_MODELS" not in sandbox_env

    def test_unpinned_mint_is_not_stamped(self, mint_settings):
        env = {"AI_GATEWAY_TOKEN": "phe", "AI_GATEWAY_PRODUCT": "signals_scout"}
        with (
            patch.object(utils, "ai_gateway_env_vars", return_value=env),
            patch.object(utils, "record_gateway_routing"),
            patch("products.tasks.backend.models.TaskRun.update_state_atomic") as update,
        ):
            utils.run_gateway_env_vars(self._ctx(), self._task())
        update.assert_not_called()

    def test_reprovision_without_a_pinned_token_clears_the_stamp(self, mint_settings):
        ctx = self._ctx()
        ctx.state = {"ai_stage": "scout:logs", "ai_gateway_product": "slack_app"}
        env = {"AI_GATEWAY_TOKEN": "phe", "AI_GATEWAY_PRODUCT": "signals_scout"}
        with (
            patch.object(utils, "ai_gateway_env_vars", return_value=env),
            patch.object(utils, "record_gateway_routing"),
            patch("products.tasks.backend.models.TaskRun.update_state_atomic") as update,
        ):
            utils.run_gateway_env_vars(ctx, self._task())
        update.assert_called_once_with("00000000-0000-4000-8000-000000000007", remove_keys=["ai_gateway_product"])

    @pytest.mark.parametrize(
        "failure,error_type",
        [
            (503, ProcessTaskTransientError),
            (429, ProcessTaskTransientError),
            (requests.Timeout("unavailable"), ProcessTaskTransientError),
            ("pin_write", ProcessTaskTransientError),
            (401, GatewayTokenUnavailableError),
            ("untrusted", GatewayTokenUnavailableError),
            ("not_routed", GatewayTokenUnavailableError),
            ("no_mint_key", GatewayTokenUnavailableError),
        ],
    )
    def test_pi_scout_does_not_fall_back_when_gateway_mint_fails(self, mint_settings, failure, error_type):
        ctx = self._ctx()
        ctx.task_runtime = "pi"
        task = self._task()
        task.internal = failure != "untrusted"
        ctx.model = "deepseek-ai/deepseek-v4.1-flash-1017-fast"
        if failure == "not_routed":
            mint_settings.SANDBOX_AI_GATEWAY_PRODUCTS = "signals_research"
        elif failure == "no_mint_key":
            mint_settings.SANDBOX_AI_GATEWAY_MINT_KEY = ""
        with (
            patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post,
            patch("products.tasks.backend.temporal.process_task.ai_gateway_token.time.sleep"),
            patch("products.tasks.backend.models.TaskRun.update_state_atomic") as update,
            patch.dict(utils.PRODUCT_ALLOWED_MODELS, {"signals_scout": [ctx.model]}),
            patch.object(utils, "record_gateway_routing"),
        ):
            post.return_value.status_code = failure if isinstance(failure, int) else 201
            post.return_value.json.return_value = {"token": "phe_scout"}
            if isinstance(failure, Exception):
                post.side_effect = failure
            if failure == "pin_write":
                update.side_effect = OperationalError("unavailable")
                ctx.state["ai_gateway_product"] = "slack_app"
            with pytest.raises(error_type) as raised:
                utils.run_gateway_env_vars(ctx, task)
            assert raised.value.non_retryable is (error_type is GatewayTokenUnavailableError)
            if error_type is ProcessTaskTransientError:
                post.side_effect = None
                post.return_value.status_code = 201
                update.side_effect = None
                assert utils.run_gateway_env_vars(ctx, task)["AI_GATEWAY_TOKEN"] == "phe_scout"
            elif failure == 401:
                assert post.call_count == 1
            else:
                post.assert_not_called()

    def test_routing_is_not_returned_when_accounting_write_fails(self) -> None:
        with (
            patch.object(utils, "ai_gateway_env_vars", return_value={"AI_GATEWAY_TOKEN": "phe"}),
            patch.object(utils, "record_gateway_routing", side_effect=OperationalError("unavailable")),
            pytest.raises(OperationalError, match="unavailable"),
        ):
            utils.run_gateway_env_vars(self._ctx(), self._task())

    @pytest.mark.parametrize("origin_product,product", [("slack", "slack_app"), ("user_created", "posthog_code")])
    def test_a_pinned_token_the_stamp_could_not_record_fails_the_attempt(self, mint_settings, origin_product, product):
        ctx = self._ctx()
        ctx.origin_product = origin_product
        ctx.state = {"interaction_origin": "slack"}
        task = self._task()
        task.internal = False
        env = {"AI_GATEWAY_URL": "url", "AI_GATEWAY_TOKEN": "phe", "AI_GATEWAY_PRODUCT": product}
        with (
            patch.object(utils, "ai_gateway_env_vars", return_value=env),
            patch.object(utils, "record_gateway_routing"),
            patch(
                "products.tasks.backend.models.TaskRun.update_state_atomic",
                side_effect=RuntimeError("postgres is down"),
            ),
            pytest.raises(ProcessTaskTransientError, match="pin_unrecorded"),
        ):
            utils.run_gateway_env_vars(ctx, task)

    def test_a_posthog_code_refusal_keeps_its_class_and_message_through_the_wrapper(self, mint_settings):
        ctx = self._ctx()
        ctx.origin_product = "user_created"
        task = self._task()
        task.internal = False
        refusal = GatewayTokenUnavailableError("This organization is deactivated.", {})
        with (
            patch.object(utils, "ai_gateway_env_vars", side_effect=refusal),
            patch.object(utils, "record_gateway_routing"),
            pytest.raises(GatewayTokenUnavailableError, match="This organization is deactivated."),
        ):
            utils.run_gateway_env_vars(ctx, task)

    def test_an_unpinned_token_survives_a_failed_stamp_removal(self, mint_settings):
        ctx = self._ctx()
        ctx.state = {"ai_stage": "scout:logs", "ai_gateway_product": "slack_app"}
        env = {"AI_GATEWAY_TOKEN": "phe", "AI_GATEWAY_PRODUCT": "signals_scout"}
        with (
            patch.object(utils, "ai_gateway_env_vars", return_value=env),
            patch.object(utils, "record_gateway_routing"),
            patch(
                "products.tasks.backend.models.TaskRun.update_state_atomic",
                side_effect=RuntimeError("postgres is down"),
            ),
        ):
            out = utils.run_gateway_env_vars(ctx, self._task())
        assert out["AI_GATEWAY_TOKEN"] == "phe"


class TestUserPinAndCapOverride:
    def _response(self, body):
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = body
        response.text = ""
        return response

    def test_mint_pins_the_acting_user(self, mint_settings):
        with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
            post.return_value = self._response({"token": "phe_abc"})
            mint_scoped_token(ai_product="signals_scout", team_id=123, user="user-distinct-1", run_id="run-1")
        assert post.call_args.kwargs["json"]["user"] == "user-distinct-1"
        assert post.call_args.kwargs["json"]["run"] == "run-1"

    def test_mint_omits_user_when_unknown(self, mint_settings):
        with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
            post.return_value = self._response({"token": "phe_abc"})
            mint_scoped_token(ai_product="signals_scout", team_id=123)
        assert "user" not in post.call_args.kwargs["json"]
        assert "run" not in post.call_args.kwargs["json"]

    def test_cap_override_applies_per_team(self, mint_settings):
        mint_settings.SANDBOX_AI_GATEWAY_TOKEN_CAP_USD_OVERRIDES = '{"2": "10"}'
        with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
            post.return_value = self._response({"token": "phe_abc"})
            mint_scoped_token(ai_product="signals_scout_suggestions", team_id=2)
            mint_scoped_token(ai_product="signals_scout_suggestions", team_id=123)
        assert post.call_args_list[0].kwargs["json"]["cap_usd"] == "10"
        assert post.call_args_list[1].kwargs["json"]["cap_usd"] == "3"

    def test_cap_product_override_beats_team_override(self, mint_settings):
        mint_settings.SANDBOX_AI_GATEWAY_TOKEN_CAP_USD_OVERRIDES = '{"2": "10"}'
        mint_settings.SANDBOX_AI_GATEWAY_TOKEN_CAP_USD_PRODUCT_OVERRIDES = '{"signals_implementation": "15"}'
        with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
            post.return_value = self._response({"token": "phe_abc"})
            mint_scoped_token(ai_product="signals_implementation", team_id=2)
            mint_scoped_token(ai_product="signals_scout_suggestions", team_id=2)
        assert post.call_args_list[0].kwargs["json"]["cap_usd"] == "15"
        assert post.call_args_list[1].kwargs["json"]["cap_usd"] == "10"

    @pytest.mark.parametrize("invalid_product_cap", ["", True, 0, -1, "0.0000001", "10000.000001", "NaN"])
    def test_invalid_product_cap_keeps_the_product_default(self, mint_settings, invalid_product_cap):
        mint_settings.SANDBOX_AI_GATEWAY_TOKEN_CAP_USD_OVERRIDES = '{"2": "10"}'
        mint_settings.SANDBOX_AI_GATEWAY_TOKEN_CAP_USD_PRODUCT_OVERRIDES = json.dumps(
            {"signals_implementation": invalid_product_cap, "signals_scout_suggestions": invalid_product_cap}
        )
        with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
            post.return_value = self._response({"token": "phe_abc"})
            mint_scoped_token(ai_product="signals_implementation", team_id=2)
            mint_scoped_token(ai_product="signals_scout_suggestions", team_id=2)
        # The code default for a product that has one, else the team override.
        assert [c.kwargs["json"]["cap_usd"] for c in post.call_args_list] == ["20", "10"]

    @pytest.mark.parametrize(
        "ai_product,expected_cap",
        [
            ("signals_scout", "30"),
            ("signals_implementation", "20"),
            ("signals_inbox", "75"),
            ("signals_chat", "30"),
            ("slack_app", "75"),
            ("workflows", "75"),
            ("posthog_ai", "75"),
            ("posthog_code", "500"),
            ("signals_scout_suggestions", "10"),
        ],
    )
    # A cap key that stops matching the resolver's product fails here instead of quietly
    # dropping to the default. Suggestions carry no entry and take that default on purpose.
    def test_shipped_product_caps_reach_the_mint(self, settings, ai_product, expected_cap):
        settings.SANDBOX_AI_GATEWAY_URL = "https://ai-gateway.dev.posthog.dev"
        settings.SANDBOX_AI_GATEWAY_MINT_KEY = "phs_test_mint"
        settings.SANDBOX_AI_GATEWAY_TOKEN_CAP_USD = "10"
        settings.SANDBOX_AI_GATEWAY_TOKEN_CAP_USD_OVERRIDES = ""
        # The product overrides are left alone, to assert the value the repo ships.
        with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
            post.return_value = self._response({"token": "phe_abc"})
            mint_scoped_token(ai_product=ai_product, team_id=123)
        assert post.call_args.kwargs["json"]["cap_usd"] == expected_cap

    def test_malformed_overrides_fall_back_to_default(self, mint_settings):
        mint_settings.SANDBOX_AI_GATEWAY_TOKEN_CAP_USD_OVERRIDES = "not json"
        with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
            post.return_value = self._response({"token": "phe_abc"})
            mint_scoped_token(ai_product="signals_scout_suggestions", team_id=2)
        assert post.call_args.kwargs["json"]["cap_usd"] == "3"


class TestSlackAppMint:
    def _env(self, mint_settings, *, over_quota=False, **overrides):
        mint_settings.SANDBOX_AI_GATEWAY_PRODUCTS = "slack_app"
        kwargs: dict = {
            "team_id": 123,
            "origin_product": "slack",
            "state": {"interaction_origin": "slack"},
            "model": "claude-opus-5",
            "runtime": "acp",
            **overrides,
        }
        with (
            patch(
                "products.tasks.backend.temporal.process_task.utils.mint_scoped_token", return_value="phe_abc"
            ) as mint,
            patch(
                "products.tasks.backend.temporal.process_task.ai_gateway_token._team_credit_refusal",
                return_value=("ai_credits_exhausted" if over_quota else None),
            ),
        ):
            env = ai_gateway_env_vars(**kwargs)
        return env, mint

    def _mint_response(self):
        return MagicMock(status_code=201, json=MagicMock(return_value={"token": "phe_abc"}), text="")

    def test_a_run_on_a_new_family_version_carries_the_minted_versions(self, mint_settings):
        with serve_gateway_listing(_NEW_SOL_LISTING):
            env, _ = self._env(mint_settings, model="gpt-6.3-sol")
        assert env["_AI_GATEWAY_FAMILY_MODELS"] == '["gpt-6.3-sol"]'

    @pytest.mark.parametrize("model", [None, "gpt-6.2-sol"], ids=["no_model_pinned", "a_pinned_model"])
    def test_an_unavailable_model_listing_fails_the_attempt_for_a_retry(self, mint_settings, model):
        with (
            serve_gateway_listing(()),
            pytest.raises(ProcessTaskTransientError, match="model_listing_unavailable"),
        ):
            self._env(mint_settings, model=model)

    def test_stamped_slack_run_mints(self, mint_settings):
        env, mint = self._env(mint_settings)
        assert env["AI_GATEWAY_TOKEN"] == "phe_abc"
        assert env["AI_GATEWAY_PRODUCT"] == "slack_app"
        mint.assert_called_once_with(**_mint_call("slack_app", team_id=123, user=None))

    @pytest.mark.parametrize("state", [None, {}, {"interaction_origin": "desktop"}])
    def test_run_without_slack_provenance_does_not_mint(self, mint_settings, state):
        with pytest.raises(GatewayTokenUnavailableError):
            self._env(mint_settings, state=state)

    def test_pi_run_does_not_mint(self, mint_settings):
        with pytest.raises(GatewayTokenUnavailableError):
            self._env(mint_settings, runtime="pi")

    @pytest.mark.parametrize(
        "model", ["claude-opus-3", "@cf/zai-org/glm-5.2", "zai-org/glm-5.3", "deepseek-ai/deepseek-v4-flash-0731"]
    )
    def test_model_outside_the_pin_does_not_mint(self, mint_settings, model):
        with pytest.raises(GatewayTokenUnavailableError):
            self._env(mint_settings, model=model)

    @pytest.mark.parametrize("model", [None, "anthropic/claude-opus-5", "gpt-5.6-terra", "moonshotai/kimi-k3"])
    def test_unset_or_pinned_model_mints(self, mint_settings, model):
        env, mint = self._env(mint_settings, model=model)
        assert env["AI_GATEWAY_TOKEN"] == "phe_abc"
        mint.assert_called_once()

    def test_team_out_of_ai_credits_does_not_mint(self, mint_settings):
        with pytest.raises(GatewayTokenUnavailableError):
            self._env(mint_settings, over_quota=True)

    def test_credit_lookup_failure_fails_the_attempt_for_a_retry(self, mint_settings):
        mint_settings.SANDBOX_AI_GATEWAY_PRODUCTS = "slack_app"
        with (
            patch("products.tasks.backend.temporal.process_task.utils.mint_scoped_token") as mint,
            patch(
                "products.tasks.backend.temporal.process_task.ai_gateway_token._team_credit_refusal",
                side_effect=RuntimeError("billing is down"),
            ),
            pytest.raises(ProcessTaskTransientError, match="ai_credits_unknown"),
        ):
            ai_gateway_env_vars(
                team_id=123,
                origin_product="slack",
                state={"interaction_origin": "slack"},
                model="claude-opus-5",
                runtime="acp",
            )
        mint.assert_not_called()

    def test_credit_lookup_failure_names_its_own_refusal(self):
        with patch(
            "products.tasks.backend.temporal.process_task.ai_gateway_token._team_credit_refusal",
            side_effect=RuntimeError("billing is down"),
        ):
            refusal = mint_refusal(
                "slack_app", team_id=123, state={"interaction_origin": "slack"}, model=None, runtime="acp"
            )
        assert refusal == "ai_credits_unknown"

    # The provenance gate is only as strong as PATCH protection on the key it reads.
    def test_provenance_key_is_patch_protected(self):
        from products.tasks.backend.facade.api import _PROTECTED_RUN_STATE_KEYS

        assert "interaction_origin" in _PROTECTED_RUN_STATE_KEYS

    def test_internal_slack_helper_run_mints(self, mint_settings):
        env, mint = self._env(mint_settings, state={"ai_stage": "repo_selection"}, internal=True)
        assert env["AI_GATEWAY_TOKEN"] == "phe_abc"
        assert env["AI_GATEWAY_PRODUCT"] == "slack_app"
        mint.assert_called_once()

    def test_run_after_a_stamped_run_mints(self, mint_settings):
        env, mint = self._env(mint_settings, state={"run_source": "manual"}, prior_slack_run=True)
        assert env["AI_GATEWAY_TOKEN"] == "phe_abc"
        mint.assert_called_once()

    def test_unstamped_caller_run_still_does_not_mint(self, mint_settings):
        with pytest.raises(GatewayTokenUnavailableError):
            self._env(mint_settings, state={"run_source": "manual"})

    @pytest.mark.parametrize("overrides", [{"runtime": "pi"}, {"model": "claude-opus-3"}])
    def test_other_gates_still_refuse_an_internal_helper_run(self, mint_settings, overrides):
        with pytest.raises(GatewayTokenUnavailableError):
            self._env(mint_settings, state={"ai_stage": "repo_selection"}, internal=True, **overrides)

    def test_internal_does_not_admit_a_non_slack_origin(self, mint_settings):
        mint_settings.SANDBOX_AI_GATEWAY_PRODUCTS = "slack_app,background_agents"
        with pytest.raises(ProcessTaskFatalError):
            self._env(mint_settings, origin_product="user_created", state=None, internal=True)

    def test_mint_outcomes_name_their_reason_in_the_message(self, mint_settings, caplog):
        with (
            caplog.at_level(logging.INFO),
            patch(
                "products.tasks.backend.logic.services.desktop_gateway_token.posthoganalytics.default_client"
            ) as client,
            pytest.raises(GatewayTokenUnavailableError),
        ):
            self._env(mint_settings, state={"run_source": "manual"})
        skipped = [r for r in caplog.records if "mint refused" in r.getMessage()]
        assert skipped, "no mint-refused line was logged"
        assert "no_slack_provenance" in skipped[0].getMessage()
        client.metrics.count.assert_called_once_with(
            "tasks.gateway_token.refused",
            1,
            attributes={"surface": "sandbox", "ai_product": "slack_app", "reason": "no_slack_provenance"},
        )
        assert "slack_app" in skipped[0].getMessage()

    def test_mint_failure_names_its_error_in_the_message(self, mint_settings, caplog):
        with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
            post.return_value = MagicMock(status_code=429, text="mint rate limit exceeded")
            with caplog.at_level(logging.WARNING):
                assert mint_scoped_token(ai_product="slack_app", team_id=123) is None
        failed = [r for r in caplog.records if "mint failed" in r.getMessage()]
        assert failed, "no mint-failed line was logged"
        assert "HTTP 429" in failed[0].getMessage()
        assert "slack_app" in failed[0].getMessage()

    # The mocked tests never run the JSON lookup; this one does.
    @pytest.mark.django_db
    def test_earlier_slack_stamp_is_found_in_the_database(self):
        from products.tasks.backend.models import Task, TaskRun
        from products.tasks.backend.temporal.process_task.utils import _task_has_stamped_slack_run

        organization = Organization.objects.create(name="Slack Org")
        team = Team.objects.create(organization=organization, name="Slack Team")
        task = Task.objects.create(
            team=team, title="From Slack", description="thread", origin_product=Task.OriginProduct.SLACK
        )
        unstamped = {"run_source": "manual"}
        assert _task_has_stamped_slack_run(task, "slack", unstamped) is False

        # The run being provisioned is already a row, so matching any run would vouch for every Slack run.
        TaskRun.objects.create(task=task, team=team, status=TaskRun.Status.QUEUED, state=unstamped)
        assert _task_has_stamped_slack_run(task, "slack", unstamped) is False

        TaskRun.objects.create(
            task=task, team=team, status=TaskRun.Status.COMPLETED, state={"interaction_origin": "slack"}
        )
        assert _task_has_stamped_slack_run(task, "slack", unstamped) is True
        other = Task.objects.create(
            team=team, title="Other", description="other", origin_product=Task.OriginProduct.SLACK
        )
        assert _task_has_stamped_slack_run(other, "slack", unstamped) is False

    @pytest.mark.django_db
    def test_quota_check_reads_the_team_token_and_bucket(self):
        from ee.billing.quota_limiting import QuotaResource

        organization = Organization.objects.create(name="Quota Org")
        team = Team.objects.create(organization=organization, name="Quota Team")
        ai_credits_limited = {QuotaResource.AI_CREDITS: True, QuotaResource.POSTHOG_CODE_CREDITS: False}
        with patch(
            "ee.billing.quota_limiting.get_fresh_team_limited_resources", return_value=ai_credits_limited
        ) as quota:
            assert _team_credit_refusal(team.id, "ai_credits") == "ai_credits_exhausted"
            assert _team_credit_refusal(team.id + 10_000, "ai_credits") is None
            assert _team_credit_refusal(team.id, "posthog_code_credits") is None
        assert [lookup.args for lookup in quota.call_args_list] == [(team.api_token,), (team.api_token,)]

    @pytest.mark.django_db
    def test_quota_check_ignores_a_stale_cached_limit(self):
        from ee.billing.quota_limiting import QuotaResource

        organization = Organization.objects.create(name="Just Paid Org")
        team = Team.objects.create(organization=organization, name="Just Paid Team")
        with (
            patch("ee.billing.quota_limiting.is_team_limited", return_value=True),
            patch(
                "ee.billing.quota_limiting.get_fresh_team_limited_resources",
                return_value={QuotaResource.AI_CREDITS: False},
            ),
        ):
            assert _team_credit_refusal(team.id, "ai_credits") is None

    @pytest.mark.django_db
    def test_deactivated_org_refuses_before_the_bucket_is_read(self):
        organization = Organization.objects.create(name="Gone Org", is_active=False)
        team = Team.objects.create(organization=organization, name="Gone Team")
        with patch("ee.billing.quota_limiting.get_fresh_team_limited_resources") as quota:
            assert _team_credit_refusal(team.id, "ai_credits") == "org_deactivated"
        quota.assert_not_called()

    @pytest.mark.parametrize(
        "listing,mint_kwargs,family_versions",
        [
            ((), {}, []),
            (_NEW_SOL_LISTING, {}, ["gpt-6.3-sol"]),
            ((), {"family_models": ("gpt-6.3-sol",)}, ["gpt-6.3-sol"]),
            (_NEW_SOL_LISTING, {"family_models": ()}, []),
        ],
        ids=[
            "no_listed_versions",
            "new_version_of_an_allowed_family",
            "versions_the_caller_resolved",
            "caller_resolved_no_versions",
        ],
    )
    def test_mint_carries_the_first_party_pin(self, mint_settings, listing, mint_kwargs, family_versions):
        with (
            serve_gateway_listing(listing),
            patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post,
        ):
            post.return_value = self._mint_response()
            assert mint_scoped_token(ai_product="slack_app", team_id=2, **mint_kwargs) == "phe_abc"
        body = post.call_args.kwargs["json"]
        assert body["product"] == "slack_app"
        assert body["allowed_models"] == [*_PRODUCT_ALLOWED_MODELS["slack_app"], *family_versions]

    def test_ttl_covers_the_sandbox_lifetime(self, mint_settings):
        mint_settings.SANDBOX_AI_GATEWAY_TOKEN_TTL_SECONDS = 0
        mint_settings.TASKS_MAX_RUN_DURATION_SECONDS = 3 * 60 * 60
        with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
            post.return_value = self._mint_response()
            mint_scoped_token(ai_product="slack_app", team_id=2)
        assert post.call_args.kwargs["json"]["ttl_seconds"] == MAX_SANDBOX_TTL_SECONDS + 3600


_CREDIT_LOOKUP = "products.tasks.backend.temporal.process_task.ai_gateway_token._team_credit_refusal"
_POSTHOG_CODE_GATE = "products.tasks.backend.temporal.process_task.ai_gateway_token._posthog_code_refusal"


class TestMintRefusalScope:
    def test_ai_credits_billed_products(self):
        assert AI_CREDITS_BILLED_PRODUCTS == {"posthog_ai", "slack_app", "workflows"}
        assert AI_CREDITS_BILLED_PRODUCTS <= MINTABLE_PRODUCTS

    def test_product_credit_buckets_are_quota_resources(self):
        from ee.billing.quota_limiting import QuotaResource

        assert PRODUCT_CREDIT_BUCKET == {
            "posthog_ai": "ai_credits",
            "posthog_code": "posthog_code_credits",
            "slack_app": "ai_credits",
            "workflows": "ai_credits",
        }
        assert set(PRODUCT_CREDIT_BUCKET.values()) == {
            QuotaResource.AI_CREDITS.value,
            QuotaResource.POSTHOG_CODE_CREDITS.value,
        }

    def test_posthog_code_refuses_on_its_own_bucket(self):
        with (
            patch(_POSTHOG_CODE_GATE, return_value=None),
            patch(_CREDIT_LOOKUP, return_value="posthog_code_credits_exhausted") as quota,
        ):
            refusal = mint_refusal("posthog_code", team_id=2, state=None, model=None, runtime="acp")
        assert refusal == "posthog_code_credits_exhausted"
        quota.assert_called_once_with(2, "posthog_code_credits")

    def test_lookup_failure_names_the_bucket(self):
        with patch(_POSTHOG_CODE_GATE, return_value=None), patch(_CREDIT_LOOKUP, side_effect=RuntimeError("down")):
            refusal = mint_refusal("posthog_code", team_id=2, state=None, model=None, runtime="acp")
        assert refusal == "posthog_code_credits_unknown"

    def test_deactivated_org_does_not_mint(self):
        with patch(_CREDIT_LOOKUP, return_value="org_deactivated"):
            assert mint_refusal("workflows", team_id=2, state=None, model=None, runtime="acp") == "org_deactivated"

    @pytest.mark.parametrize(
        "product,origin,internal,expected",
        [
            ("account_audit", "account_audit", True, None),
            ("account_audit", "account_audit", False, "no_account_audit_provenance"),
            ("autoresearch", "autoresearch", True, None),
            ("autoresearch", "autoresearch", False, "no_autoresearch_provenance"),
            ("autoresearch", "business_knowledge", True, "no_autoresearch_provenance"),
        ],
    )
    def test_reserved_product_requires_its_own_server_origin(self, product, origin, internal, expected):
        assert (
            mint_refusal(
                product, team_id=2, state=None, model=None, runtime="acp", internal=internal, origin_product=origin
            )
            == expected
        )

    @pytest.mark.parametrize("product", ["workflows", "review_hog", "signals_scout"])
    def test_slack_provenance_gate_leaves_other_products_alone(self, product):
        with patch(_CREDIT_LOOKUP, return_value=None):
            assert mint_refusal(product, team_id=2, state=None, model=None, runtime="acp") is None

    @pytest.mark.parametrize("product", ["workflows", "review_hog", "signals_scout", "posthog_ai"])
    def test_pi_runs_of_other_products_never_mint(self, product):
        assert mint_refusal(product, team_id=2, state=None, model=None, runtime="pi") == "pi_runtime"

    @pytest.mark.parametrize(
        "internal,origin,expected",
        [(True, "signals_scout", None), (False, "signals_scout", "pi_runtime"), (True, "loop", "pi_runtime")],
    )
    def test_pi_scout_requires_server_provenance(self, internal, origin, expected):
        assert (
            mint_refusal(
                "signals_scout",
                team_id=2,
                state=None,
                model="deepseek-ai/deepseek-v4.1-flash-1017-fast",
                runtime="pi",
                internal=internal,
                origin_product=origin,
            )
            == expected
        )

    @pytest.mark.parametrize("product", ["posthog_ai", "workflows", "review_hog", "onboarding", "conversations"])
    def test_pinned_products_refuse_an_off_pin_model(self, product):
        refusal = mint_refusal(
            product,
            team_id=2,
            state=None,
            model="claude-opus-3",
            runtime="acp",
            internal=True,
            origin_product="support_reply",
        )
        assert refusal == "model_outside_pin"

    @pytest.mark.parametrize("product", ["posthog_ai", "workflows", "review_hog"])
    def test_family_products_ask_for_a_retry_while_the_listing_is_unavailable(self, product):
        with serve_gateway_listing(()):
            refusal = mint_refusal(
                product,
                team_id=2,
                state=None,
                model="gpt-6.2-sol",
                runtime="acp",
                internal=True,
                origin_product="support_reply",
            )
        assert refusal == "model_listing_unavailable"

    def test_unpinned_products_take_any_model(self):
        assert mint_refusal("signals_scout", team_id=2, state=None, model="zai-org/glm-5.3", runtime="acp") is None

    @pytest.mark.parametrize(
        "product", ["review_hog", "signals_scout", "signals_implementation", "onboarding", "conversations"]
    )
    def test_products_billed_elsewhere_skip_the_credit_check(self, product):
        with patch(_CREDIT_LOOKUP, return_value="ai_credits_exhausted") as quota:
            assert (
                mint_refusal(
                    product,
                    team_id=2,
                    state=None,
                    model=None,
                    runtime="acp",
                    internal=True,
                    origin_product="support_reply",
                )
                is None
            )
        quota.assert_not_called()


class TestWorkflowsMint:
    def _env(self, mint_settings, *, over_quota=False, **overrides):
        mint_settings.SANDBOX_AI_GATEWAY_PRODUCTS = "workflows"
        kwargs: dict = {
            "team_id": 123,
            "origin_product": "workflow",
            "state": None,
            "model": "claude-opus-5",
            "runtime": "acp",
            **overrides,
        }
        with (
            patch(
                "products.tasks.backend.temporal.process_task.utils.mint_scoped_token", return_value="phe_abc"
            ) as mint,
            patch(_CREDIT_LOOKUP, return_value=("ai_credits_exhausted" if over_quota else None)),
        ):
            env = ai_gateway_env_vars(**kwargs)
        return env, mint

    def test_workflow_run_mints_a_workflows_token(self, mint_settings):
        env, mint = self._env(mint_settings)
        assert env["AI_GATEWAY_TOKEN"] == "phe_abc"
        assert env["AI_GATEWAY_PRODUCT"] == "workflows"
        mint.assert_called_once_with(**_mint_call("workflows", team_id=123, user=None))

    def test_pi_run_does_not_mint(self, mint_settings):
        with pytest.raises(GatewayTokenUnavailableError):
            self._env(mint_settings, runtime="pi")

    @pytest.mark.parametrize("model", ["claude-opus-3", "@cf/zai-org/glm-5.2", "zai-org/glm-5.3"])
    def test_model_outside_the_pin_does_not_mint(self, mint_settings, model):
        with pytest.raises(GatewayTokenUnavailableError):
            self._env(mint_settings, model=model)

    def test_served_model_mints(self, mint_settings):
        env, mint = self._env(mint_settings, model="moonshotai/kimi-k3")
        assert env["AI_GATEWAY_TOKEN"] == "phe_abc"
        mint.assert_called_once()

    def test_team_out_of_ai_credits_fails_the_run(self, mint_settings):
        with pytest.raises(GatewayTokenUnavailableError, match="used its monthly PostHog AI credits"):
            self._env(mint_settings, over_quota=True)

    def test_credit_lookup_failure_does_not_mint(self, mint_settings):
        with patch(_CREDIT_LOOKUP, side_effect=RuntimeError("billing is down")):
            refusal = mint_refusal("workflows", team_id=123, state=None, model="claude-opus-5", runtime="acp")
        assert refusal == "ai_credits_unknown"

    def test_mint_carries_the_first_party_pin(self, mint_settings):
        response = MagicMock(status_code=201, json=MagicMock(return_value={"token": "phe_abc"}), text="")
        with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
            post.return_value = response
            assert mint_scoped_token(ai_product="workflows", team_id=2) == "phe_abc"
        body = post.call_args.kwargs["json"]
        assert body["product"] == "workflows"
        assert body["allowed_models"] == product_pin("workflows")

    def test_ttl_covers_the_background_run_cap(self, mint_settings):
        mint_settings.SANDBOX_AI_GATEWAY_TOKEN_TTL_SECONDS = 0
        mint_settings.TASKS_MAX_RUN_DURATION_SECONDS = 3 * 60 * 60
        response = MagicMock(status_code=201, json=MagicMock(return_value={"token": "phe_abc"}), text="")
        with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
            post.return_value = response
            mint_scoped_token(ai_product="workflows", team_id=2)
        assert post.call_args.kwargs["json"]["ttl_seconds"] == 4 * 60 * 60


class TestPosthogAiMint:
    def _env(self, mint_settings, *, over_quota=False, **overrides):
        mint_settings.SANDBOX_AI_GATEWAY_PRODUCTS = "posthog_ai"
        kwargs: dict = {
            "team_id": 123,
            "origin_product": "posthog_ai",
            "state": None,
            "model": "claude-opus-4-8",
            "runtime": "acp",
            **overrides,
        }
        with (
            patch(
                "products.tasks.backend.temporal.process_task.utils.mint_scoped_token", return_value="phe_abc"
            ) as mint,
            patch(_CREDIT_LOOKUP, return_value="ai_credits_exhausted" if over_quota else None),
        ):
            env = ai_gateway_env_vars(**kwargs)
        return env, mint

    def test_posthog_ai_run_mints_a_posthog_ai_token(self, mint_settings):
        env, mint = self._env(mint_settings)
        assert env["AI_GATEWAY_TOKEN"] == "phe_abc"
        assert env["AI_GATEWAY_PRODUCT"] == "posthog_ai"
        mint.assert_called_once_with(**_mint_call("posthog_ai", team_id=123, user=None))

    def test_unrouted_posthog_ai_run_fails_without_minting(self, mint_settings):
        mint_settings.SANDBOX_AI_GATEWAY_PRODUCTS = "workflows"
        with (
            patch("products.tasks.backend.temporal.process_task.utils.mint_scoped_token") as mint,
            pytest.raises(ProcessTaskFatalError, match="isn't configured"),
        ):
            ai_gateway_env_vars(team_id=123, origin_product="posthog_ai", model="claude-opus-4-8", runtime="acp")
        mint.assert_not_called()

    @pytest.mark.parametrize("model", ["claude-opus-3", "@cf/zai-org/glm-5.2", "zai-org/glm-5.3"])
    def test_model_outside_the_pin_does_not_mint(self, mint_settings, model):
        with pytest.raises(GatewayTokenUnavailableError):
            self._env(mint_settings, model=model)

    def test_served_model_mints(self, mint_settings):
        env, mint = self._env(mint_settings, model="moonshotai/kimi-k3")
        assert env["AI_GATEWAY_TOKEN"] == "phe_abc"
        mint.assert_called_once()

    def test_team_out_of_ai_credits_does_not_mint(self, mint_settings):
        with pytest.raises(GatewayTokenUnavailableError):
            self._env(mint_settings, over_quota=True)

    def test_mint_carries_the_first_party_pin(self, mint_settings):
        response = MagicMock(status_code=201, json=MagicMock(return_value={"token": "phe_abc"}), text="")
        with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
            post.return_value = response
            assert mint_scoped_token(ai_product="posthog_ai", team_id=2) == "phe_abc"
        body = post.call_args.kwargs["json"]
        assert body["product"] == "posthog_ai"
        assert body["allowed_models"] == product_pin("posthog_ai")

    def test_ttl_covers_the_sandbox_lifetime(self, mint_settings):
        mint_settings.SANDBOX_AI_GATEWAY_TOKEN_TTL_SECONDS = 0
        mint_settings.TASKS_MAX_RUN_DURATION_SECONDS = 3 * 60 * 60
        response = MagicMock(status_code=201, json=MagicMock(return_value={"token": "phe_abc"}), text="")
        with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
            post.return_value = response
            mint_scoped_token(ai_product="posthog_ai", team_id=2)
        assert post.call_args.kwargs["json"]["ttl_seconds"] == MAX_SANDBOX_TTL_SECONDS + 3600


@pytest.mark.parametrize(
    "origin,internal,mints",
    [
        ("account_audit", True, True),
        ("account_audit", False, False),
        ("autoresearch", True, True),
        ("autoresearch", False, False),
    ],
)
def test_reserved_origin_cost_routing_requires_server_provenance(
    settings: Settings, origin: str, internal: bool, mints: bool
) -> None:
    settings.SANDBOX_AI_GATEWAY_URL = "https://ai-gateway.example.com"
    settings.SANDBOX_AI_GATEWAY_PRODUCTS = origin
    settings.SANDBOX_AI_GATEWAY_MINT_KEY = "phs_test_mint"
    # A non-internal reserved origin resolves to posthog_code, which is unrouted here.
    resolves_to_posthog_code = not internal
    with patch("products.tasks.backend.temporal.process_task.utils.mint_scoped_token", return_value="phe_test") as mint:
        refused = False
        try:
            env = ai_gateway_env_vars(
                team_id=123, origin_product=origin, internal=internal, model="claude-sonnet-5", runtime="acp"
            )
        except ProcessTaskFatalError:
            refused, env = True, {}
    assert refused is resolves_to_posthog_code
    assert ("AI_GATEWAY_TOKEN" in env) is mints
    assert mint.called is mints
    if mints:
        mint.assert_called_once_with(**_mint_call(origin, team_id=123, user=None))


@pytest.mark.parametrize("internal", [True, False])
def test_support_reply_mint_requires_server_provenance(settings: Settings, internal: bool) -> None:
    settings.SANDBOX_AI_GATEWAY_URL = "https://ai-gateway.example.com"
    settings.SANDBOX_AI_GATEWAY_PRODUCTS = "conversations"
    settings.SANDBOX_AI_GATEWAY_MINT_KEY = "phs_test_mint"
    with patch("products.tasks.backend.temporal.process_task.utils.mint_scoped_token", return_value="phe_test") as mint:
        if internal:
            env = ai_gateway_env_vars(
                team_id=123, origin_product="support_reply", internal=True, model=None, runtime="acp"
            )
            assert env["AI_GATEWAY_TOKEN"] == "phe_test"
            mint.assert_called_once_with(**_mint_call("conversations", team_id=123, user=None))
        else:
            with pytest.raises(ProcessTaskFatalError):
                ai_gateway_env_vars(
                    team_id=123, origin_product="support_reply", internal=False, model=None, runtime="acp"
                )
            mint.assert_not_called()


class TestPosthogCodeSandboxMint:
    @pytest.fixture(autouse=True)
    def billing_decides_the_plan(self, settings):
        settings.DEBUG = False

    def _team(self, *, paid: bool) -> Team:
        organization = Organization.objects.create(name="Code Org")
        if paid:
            organization.available_product_features = [
                {"key": AvailableFeature.POSTHOG_CODE_USAGE, "name": "PostHog Desktop usage billing"}
            ]
            organization.save()
        return Team.objects.create(organization=organization, name="Code Team")

    def _mint_response(self, token="phe_abc", expires_at="2026-09-24T12:00:00Z"):
        return MagicMock(status_code=201, json=MagicMock(return_value={"token": token, "expires_at": expires_at}))

    def test_posthog_code_is_mintable_and_sandbox_bound(self):
        assert "posthog_code" in MINTABLE_PRODUCTS
        assert "posthog_code" in SANDBOX_BOUND_MINTABLE_PRODUCTS

    def test_pin_fits_the_gateway_and_keeps_the_ids_older_builds_call(self):
        pin = product_pin("posthog_code")
        assert pin is not None
        assert len(pin) == len(set(pin))
        assert len(gateway_pin(pin)) <= MAX_GATEWAY_PIN_LENGTH
        assert "gpt-6.1-terra" not in pin
        assert set(SDK_IMPLICIT_MODELS) <= set(pin)
        assert {"gpt-5.4", "gpt-5.3-codex", "gpt-5-mini", "zai-org/glm-5.2"} <= set(pin)

    def test_free_pin_carries_the_go_spelling_of_every_cf_id(self):
        pin = set(FREE_TIER_MODELS)
        assert {entry.removeprefix("@cf/") for entry in pin if entry.startswith("@cf/")} <= pin

    def test_free_pin_is_the_legacy_free_tier_in_both_glm_spellings(self):
        assert FREE_TIER_MODELS == [
            "@cf/zai-org/glm-5.2",
            "zai-org/glm-5.2",
            "deepseek-ai/deepseek-v4-flash-0731",
            "deepseek-ai/deepseek-v4.1-flash-1017",
            "moonshotai/kimi-k3",
            "moonshotai/kimi-k3.1-pro",
            "zai-org/glm-5.3-flash",
        ]
        assert _PRODUCT_ALLOWED_MODELS[FREE_TIER_PIN_KEY] == FREE_TIER_MODELS

    @pytest.mark.parametrize(
        "model",
        [
            "@cf/zai-org/glm-5.2",
            "zai-org/glm-5.2",
            "zai-org/glm-5.3-flash",
            "moonshotai/kimi-k3",
            "moonshotai/kimi-k3.1-pro",
            "deepseek-ai/deepseek-v4-flash-0731",
            "deepseek-ai/deepseek-v4.1-flash-1017",
        ],
    )
    def test_free_pin_admits_each_free_tier_spelling(self, model):
        assert model_allowed_by_pin(FREE_TIER_MODELS, model)

    def test_ttl_is_the_sandbox_lifetime_plus_an_hour(self, mint_settings):
        # The sandbox dies at its TTL and a new one mints its own token, so a leaked token
        # outlives its sandbox by the settle hour at most.
        mint_settings.SANDBOX_AI_GATEWAY_TOKEN_TTL_SECONDS = 0
        mint_settings.TASKS_MAX_RUN_DURATION_SECONDS = 3 * 60 * 60
        with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
            post.return_value = self._mint_response()
            mint_scoped_token(ai_product="posthog_code", team_id=2)
        assert post.call_args.kwargs["json"]["ttl_seconds"] == MAX_SANDBOX_TTL_SECONDS + 3600

    def test_env_product_caps_merge_onto_the_defaults(self, mint_settings):
        mint_settings.SANDBOX_AI_GATEWAY_TOKEN_CAP_USD_PRODUCT_OVERRIDES = '{"posthog_ai": "90", "review_hog": "75"}'
        caps = {product: token_cap_usd(2, product) for product in ("posthog_ai", "review_hog", "posthog_code")}
        assert caps == {"posthog_ai": "90", "review_hog": "75", "posthog_code": "500"}

    @pytest.mark.parametrize(
        "raw",
        ["{'posthog_code': '5'}", '["posthog_code"]', '{"posthog_code": "5", "posthog_ai": "not a number"}'],
    )
    def test_bad_product_caps_keep_the_defaults_and_are_captured_once(self, mint_settings, raw):
        valid_caps.cache_clear()
        mint_settings.SANDBOX_AI_GATEWAY_TOKEN_CAP_USD_PRODUCT_OVERRIDES = raw
        with patch("products.tasks.backend.logic.services.desktop_gateway_token.capture_exception") as capture:
            caps = [token_cap_usd(2, "posthog_ai") for _ in range(3)]
        assert caps == ["75"] * 3
        capture.assert_called_once()

    def test_a_valid_entry_survives_an_invalid_sibling(self, mint_settings):
        valid_caps.cache_clear()
        mint_settings.SANDBOX_AI_GATEWAY_TOKEN_CAP_USD_PRODUCT_OVERRIDES = (
            '{"posthog_code": "450", "posthog_ai": "bad"}'
        )
        with patch("products.tasks.backend.logic.services.desktop_gateway_token.capture_exception"):
            assert token_cap_usd(2, "posthog_code") == "450"
            assert token_cap_usd(2, "posthog_ai") == "75"

    def test_a_bad_cap_map_is_reported_without_code_variables(self, mint_settings):
        valid_caps.cache_clear()
        mint_settings.SANDBOX_AI_GATEWAY_TOKEN_CAP_USD_PRODUCT_OVERRIDES = "not json"
        module = "products.tasks.backend.logic.services.desktop_gateway_token"
        with (
            patch(f"{module}.capture_exception"),
            patch(f"{module}.posthoganalytics.set_capture_exception_code_variables_context") as code_variables,
        ):
            token_cap_usd(2, "posthog_ai")
        code_variables.assert_called_once_with(False)

    def test_product_cap_beats_the_team_override(self, mint_settings):
        mint_settings.SANDBOX_AI_GATEWAY_TOKEN_CAP_USD_OVERRIDES = '{"2": "10"}'
        mint_settings.SANDBOX_AI_GATEWAY_TOKEN_CAP_USD_PRODUCT_OVERRIDES = '{"posthog_code": "500"}'
        with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
            post.return_value = self._mint_response()
            mint_scoped_token(ai_product="posthog_code", team_id=2)
        assert post.call_args.kwargs["json"]["cap_usd"] == "500"

    def test_paid_mint_sends_the_desktop_pin_and_an_explicit_pin_replaces_it(self, mint_settings):
        with patch("products.tasks.backend.temporal.process_task.ai_gateway_token.requests.post") as post:
            post.return_value = self._mint_response()
            mint_scoped_token(ai_product="posthog_code", team_id=2)
            mint_scoped_token(ai_product="posthog_code", team_id=2, allowed_models=FREE_TIER_MODELS)
        assert post.call_args_list[0].kwargs["json"]["allowed_models"] == product_pin("posthog_code")
        assert post.call_args_list[1].kwargs["json"]["allowed_models"] == gateway_pin(FREE_TIER_MODELS)

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "paid,model,routed_products,credit,token,error_type,message,counted_reason",
        [
            (
                False,
                "claude-opus-5",
                "posthog_code",
                None,
                "phe_abc",
                GatewayTokenUnavailableError,
                "free plan",
                "model_outside_free_pin",
            ),
            (
                True,
                "gpt-5.5-codex",
                "posthog_code",
                None,
                "phe_abc",
                GatewayTokenUnavailableError,
                "isn't available for PostHog Code",
                "model_outside_pin",
            ),
            (
                True,
                "claude-opus-5",
                "posthog_code",
                "posthog_code_credits_exhausted",
                "phe_abc",
                GatewayTokenUnavailableError,
                "limit",
                "posthog_code_credits_exhausted",
            ),
            (
                True,
                "claude-opus-5",
                "posthog_code",
                RuntimeError("redis down"),
                "phe_abc",
                ProcessTaskTransientError,
                "Try again in a few minutes",
                "posthog_code_credits_unknown",
            ),
            (
                True,
                "claude-opus-5",
                "posthog_code",
                None,
                None,
                ProcessTaskTransientError,
                "mint_failed",
                "mint_failed",
            ),
            (
                True,
                "claude-opus-5",
                "signals_scout",
                None,
                "phe_abc",
                ProcessTaskFatalError,
                "isn't configured",
                "not_configured",
            ),
        ],
        ids=[
            "free_off_pin_model",
            "paid_off_pin_model",
            "credits_exhausted",
            "credits_unknown",
            "mint_failed",
            "not_routed",
        ],
    )
    def test_a_posthog_code_run_without_a_token_fails_with_the_reason(
        self, mint_settings, paid, model, routed_products, credit, token, error_type, message, counted_reason
    ):
        team = self._team(paid=paid)
        mint_settings.SANDBOX_AI_GATEWAY_PRODUCTS = routed_products
        credit_patch = (
            patch(_CREDIT_LOOKUP, side_effect=credit)
            if isinstance(credit, Exception)
            else patch(_CREDIT_LOOKUP, return_value=credit)
        )
        with (
            credit_patch,
            patch("products.tasks.backend.temporal.process_task.utils.mint_scoped_token", return_value=token),
            patch(
                "products.tasks.backend.logic.services.desktop_gateway_token.posthoganalytics.default_client"
            ) as client,
            pytest.raises(error_type) as raised,
        ):
            ai_gateway_env_vars(team_id=team.id, origin_product="user_created", model=model)
        assert is_expected_activity_failure(raised.value) is (error_type is GatewayTokenUnavailableError)
        assert raised.value.non_retryable is (error_type is not ProcessTaskTransientError)
        assert message in str(raised.value)
        assert "Retrying" not in str(raised.value)
        client.metrics.count.assert_called_once_with(
            "tasks.gateway_token.refused",
            1,
            attributes={"surface": "sandbox", "ai_product": "posthog_code", "reason": counted_reason},
        )

    @pytest.mark.django_db
    def test_retry_after_credit_top_up_rechecks_credit_availability(self, mint_settings):
        team = self._team(paid=True)
        mint_settings.SANDBOX_AI_GATEWAY_PRODUCTS = "posthog_code"
        with (
            patch(_CREDIT_LOOKUP, side_effect=["posthog_code_credits_exhausted", None]) as credit,
            patch(
                "products.tasks.backend.temporal.process_task.utils.mint_scoped_token", return_value="synthetic-token"
            ) as mint,
        ):
            with pytest.raises(GatewayTokenUnavailableError) as refused:
                ai_gateway_env_vars(team_id=team.id, origin_product="user_created", model="claude-opus-5")
            assert refused.value.non_retryable is True
            mint.assert_not_called()
            env = ai_gateway_env_vars(team_id=team.id, origin_product="user_created", model="claude-opus-5")
            assert env["AI_GATEWAY_TOKEN"] == "synthetic-token"
            assert credit.call_count == 2
            mint.assert_called_once()

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "setting", ["SANDBOX_AI_GATEWAY_URL", "SANDBOX_AI_GATEWAY_MINT_KEY", "SANDBOX_AI_GATEWAY_PRODUCTS"]
    )
    @pytest.mark.parametrize("origin_product", ["user_created", "workflow"])
    def test_a_run_with_the_gateway_unconfigured_fails_and_logs(self, mint_settings, setting, origin_product):
        team = self._team(paid=True)
        mint_settings.SANDBOX_AI_GATEWAY_PRODUCTS = "posthog_code,workflows"
        setattr(mint_settings, setting, "")
        with (
            patch("products.tasks.backend.temporal.process_task.utils.mint_scoped_token") as mint,
            patch.object(utils, "logger") as log,
            pytest.raises(ProcessTaskFatalError, match="isn't configured") as raised,
        ):
            ai_gateway_env_vars(team_id=team.id, origin_product=origin_product, model="claude-opus-5")
        mint.assert_not_called()
        log.error.assert_called_once()
        assert is_expected_activity_failure(raised.value) is False
        assert raised.value.non_retryable is True

    @pytest.mark.parametrize("origin_product", ["user_created", "workflow"])
    def test_a_routing_crash_fails_the_attempt_for_a_retry(self, mint_settings, origin_product):
        ctx = MagicMock(
            claude_model_access="gateway",
            codex_model_access="gateway",
            state={},
            team_id=2,
            run_id="run-1",
            origin_product=origin_product,
        )
        task = MagicMock(is_scout_experiment=False, internal=False, stored_profile=None)
        with (
            patch.object(utils, "ai_gateway_env_vars", side_effect=RuntimeError("boom")),
            patch.object(utils, "record_gateway_routing") as record_routing,
            pytest.raises(ProcessTaskTransientError, match="mint_failed"),
        ):
            utils.run_gateway_env_vars(ctx, task)
        record_routing.assert_not_called()

    @pytest.mark.django_db
    def test_a_pi_run_mints(self):
        team = self._team(paid=True)
        with patch(_CREDIT_LOOKUP, return_value=None):
            assert mint_refusal("posthog_code", team_id=team.id, state=None, model=None, runtime="pi") is None

    @pytest.mark.django_db
    def test_off_pin_model_refuses(self):
        team = self._team(paid=True)
        with patch(_CREDIT_LOOKUP, return_value=None):
            refusal = mint_refusal("posthog_code", team_id=team.id, state=None, model="gpt-5.5-codex", runtime="acp")
        assert refusal == "model_outside_pin"

    @pytest.mark.django_db
    @pytest.mark.parametrize("model", [None, "claude-opus-5", "zai-org/glm-5.3"])
    def test_free_plan_refuses_a_model_outside_the_free_pin(self, model):
        team = self._team(paid=False)
        with patch(_CREDIT_LOOKUP, return_value=None):
            refusal = mint_refusal("posthog_code", team_id=team.id, state=None, model=model, runtime="acp")
        assert refusal == "model_outside_free_pin"

    @pytest.mark.django_db
    def test_debug_lifts_the_free_plan_refusal(self, settings):
        settings.DEBUG = True
        team = self._team(paid=False)
        with patch(_CREDIT_LOOKUP, return_value=None):
            refusal = mint_refusal("posthog_code", team_id=team.id, state=None, model="claude-opus-5", runtime="acp")
        assert refusal is None

    @pytest.mark.django_db
    def test_free_plan_mints_the_free_pin_and_stamps_it(self, mint_settings):
        team = self._team(paid=False)
        mint_settings.SANDBOX_AI_GATEWAY_PRODUCTS = "posthog_code"
        with (
            patch(_CREDIT_LOOKUP, return_value=None),
            patch(
                "products.tasks.backend.temporal.process_task.utils.mint_scoped_token", return_value="phe_abc"
            ) as mint,
        ):
            env = ai_gateway_env_vars(team_id=team.id, origin_product="user_created", model="@cf/zai-org/glm-5.2")
        # An org with no synced billing mints provisional.
        mint.assert_called_once_with(
            ai_product="posthog_code",
            team_id=team.id,
            user=None,
            allowed_models=FREE_TIER_MODELS,
            limit_tier="provisional",
        )
        assert env["AI_GATEWAY_PRODUCT"] == "posthog_code"
        assert env[utils._PIN_KEY_ENV] == FREE_TIER_PIN_KEY

    @pytest.mark.django_db
    def test_paid_plan_mints_the_product_pin(self, mint_settings):
        team = self._team(paid=True)
        mint_settings.SANDBOX_AI_GATEWAY_PRODUCTS = "posthog_code"
        with (
            patch(_CREDIT_LOOKUP, return_value=None),
            patch(
                "products.tasks.backend.temporal.process_task.utils.mint_scoped_token", return_value="phe_abc"
            ) as mint,
        ):
            env = ai_gateway_env_vars(team_id=team.id, origin_product="loop", model="claude-opus-5")
        mint.assert_called_once_with(**_mint_call("posthog_code", team_id=team.id, user=None, limit_tier="provisional"))
        assert env["AI_GATEWAY_TOKEN"] == "phe_abc"
        assert utils._PIN_KEY_ENV not in env

    @pytest.mark.django_db
    def test_the_run_user_reaches_the_limit_tier(self, mint_settings):
        team = self._team(paid=True)
        mint_settings.SANDBOX_AI_GATEWAY_PRODUCTS = "posthog_code"
        with (
            patch(_CREDIT_LOOKUP, return_value=None),
            patch(
                "products.tasks.backend.temporal.process_task.utils.posthog_code_limit_tier", return_value="power"
            ) as tier,
            patch(
                "products.tasks.backend.temporal.process_task.utils.mint_scoped_token", return_value="phe_abc"
            ) as mint,
        ):
            ai_gateway_env_vars(team_id=team.id, origin_product="user_created", distinct_id="run-user")
        tier.assert_called_once_with(team.id, "run-user")
        assert mint.call_args.kwargs["limit_tier"] == "power"

    @pytest.mark.django_db
    def test_the_worker_tier_uses_the_account_email_not_the_person(self):
        from products.tasks.backend.temporal.process_task.ai_gateway_token import posthog_code_limit_tier

        team = self._team(paid=True)
        user = User.objects.create(email="staff@posthog.com", distinct_id="run-user")
        with patch(
            "products.tasks.backend.temporal.process_task.ai_gateway_token.desktop_limit_tier", return_value="exempt"
        ) as tier:
            assert posthog_code_limit_tier(team.id, user.distinct_id) == "exempt"
            assert tier.call_args.kwargs["email"] == "staff@posthog.com"
            assert tier.call_args.kwargs["distinct_id"] == "run-user"
            posthog_code_limit_tier(team.id, "nobody")
            assert tier.call_args.kwargs["email"] is None

    def test_run_state_stamps_the_product_pin(self, mint_settings):
        env = {"AI_GATEWAY_TOKEN": "phe", "AI_GATEWAY_PRODUCT": "posthog_code"}
        with (
            patch.object(utils, "ai_gateway_env_vars", return_value=env),
            patch.object(utils, "record_gateway_routing") as routing,
            patch("products.tasks.backend.models.TaskRun.update_state_atomic") as update,
        ):
            ctx = TestProvisioningBoundaries()._ctx()
            utils.run_gateway_env_vars(ctx, TestProvisioningBoundaries()._task())
        update.assert_called_once_with(ctx.run_id, updates={"ai_gateway_product": "posthog_code"})
        assert routing.call_args.kwargs["uses_gateway"] is True

    def test_free_run_stamps_the_free_pin_and_hides_the_marker(self, mint_settings):
        env = {"AI_GATEWAY_TOKEN": "phe", "AI_GATEWAY_PRODUCT": "posthog_code", utils._PIN_KEY_ENV: FREE_TIER_PIN_KEY}
        with (
            patch.object(utils, "ai_gateway_env_vars", return_value=env),
            patch.object(utils, "record_gateway_routing"),
            patch("products.tasks.backend.models.TaskRun.update_state_atomic") as update,
        ):
            ctx = TestProvisioningBoundaries()._ctx()
            out = utils.run_gateway_env_vars(ctx, TestProvisioningBoundaries()._task())
        update.assert_called_once_with(ctx.run_id, updates={"ai_gateway_product": FREE_TIER_PIN_KEY})
        assert utils._PIN_KEY_ENV not in out
        assert out["AI_GATEWAY_TOKEN"] == "phe"

    def test_free_stamp_blocks_a_switch_to_a_paid_model(self):
        state = {"ai_gateway_product": FREE_TIER_PIN_KEY}
        assert pinned_run_allows_model(state, "moonshotai/kimi-k3")
        assert not pinned_run_allows_model(state, "claude-opus-5")
        assert pinned_run_allows_model({"ai_gateway_product": "posthog_code"}, "claude-opus-5")
