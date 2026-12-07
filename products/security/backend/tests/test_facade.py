import json

import time_machine
from posthog.test.base import BaseTest
from unittest.mock import patch

from parameterized import parameterized
from posthoganalytics.types import FeatureFlagResult
from prometheus_client import REGISTRY
from structlog.testing import capture_logs

from posthog.models import User
from posthog.redis import get_client

from products.security.backend.facade.api import (
    AccessPolicyUnavailable,
    access_refused,
    access_refused_strict,
    decide,
    gateway_credentials_revoked,
    is_email_code_exempt,
    is_enforced,
    is_signup_risk_exempt,
)
from products.security.backend.facade.contracts import SubjectInput
from products.security.backend.facade.enums import Outcome, Surface
from products.security.backend.logic import snapshot
from products.security.backend.tests.helpers import block_rule, enforcing, exempt_rule, seed_rules


def _would_block(call_site: str) -> float:
    return (
        REGISTRY.get_sample_value(
            "posthog_security_access_would_block_total",
            {"surface": "app", "call_site": call_site, "target_type": "user_uuid"},
        )
        or 0.0
    )


def _decisions(surface: str, call_site: str, outcome: str) -> float:
    return (
        REGISTRY.get_sample_value(
            "posthog_security_access_decisions_total",
            {"surface": surface, "call_site": call_site, "outcome": outcome},
        )
        or 0.0
    )


def _refusals(call_site: str) -> float:
    return (
        REGISTRY.get_sample_value(
            "posthog_security_access_refusals_total",
            {"surface": "app", "call_site": call_site, "target_type": "user_uuid"},
        )
        or 0.0
    )


class TestFacade(BaseTest):
    @parameterized.expand(
        [
            ("enforced", True, {"app": True}, True),
            ("shadow", True, {"app": False}, None),
            ("disabled", False, None, None),
            ("unavailable", None, {"app": True}, None),
            ("missing_payload", True, None, None),
            ("missing_surface", True, {}, None),
            ("invalid_surface", True, {"app": "true"}, None),
        ]
    )
    def test_strict_access_requires_explicit_enforcement(
        self, _name: str, enabled: bool | None, payload: object, expected: bool | None
    ) -> None:
        rule = block_rule(targetValue="blocked@example.com")
        seed_rules(rule)
        with patch(
            "products.security.backend.logic.enforcement.posthoganalytics.get_feature_flag_result",
            return_value=FeatureFlagResult.from_value_and_payload("security-access-enforcement", enabled, payload),
        ):
            subject = SubjectInput(email="blocked@example.com", user_uuid=str(self.user.uuid))
            if expected is None:
                with capture_logs() as logs, self.assertRaises(AccessPolicyUnavailable):
                    access_refused_strict(subject, Surface.APP, call_site="strict_test")
                event = next(log for log in logs if log["event"] == "security_access_check_unavailable")
                assert (event["user_uuid"], event["rule_id"], event["surface"]) == (
                    str(self.user.uuid),
                    rule["id"],
                    "app",
                )
            else:
                assert access_refused_strict(subject, Surface.APP, call_site="strict_test") is expected

    @parameterized.expand([("email",), ("email_root",)])
    def test_strict_matching_accepts_normalized_dotted_i_and_allows_unrelated_email(self, target_type: str) -> None:
        seed_rules(block_rule(targetType=target_type, targetValue="i\u0307brahim@example.com"))
        with enforcing("app"):
            assert access_refused_strict(
                SubjectInput(email="İbrahim@example.com"), Surface.ACCOUNT, call_site="strict_test"
            )
            assert not access_refused_strict(
                SubjectInput(email="reader@example.com"), Surface.ACCOUNT, call_site="strict_test"
            )

    @parameterized.expand([("email",), ("email_root",)])
    def test_strict_matching_keeps_localhost_email_rules(self, target_type: str) -> None:
        seed_rules(block_rule(targetType=target_type, targetValue="reader@localhost"))
        with enforcing("app"):
            assert access_refused_strict(
                SubjectInput(email="reader@localhost"), Surface.ACCOUNT, call_site="strict_test"
            )
            assert not access_refused_strict(
                SubjectInput(email="other@localhost"), Surface.ACCOUNT, call_site="strict_test"
            )

    @parameterized.expand(
        [
            ("unicode_rule", "bücher.example", "xn--bcher-kva.example", "reader", False),
            ("ascii_rule", "xn--bcher-kva.example", "bücher.example", "reader", False),
            ("legacy_unicode_rule", "☃.example", "xn--n3h.example", "reader", False),
            ("legacy_ascii_rule", "xn--n3h.example", "☃.example", "reader", False),
            ("legacy_symbol_rule", "i❤.example", "xn--i-7iq.example", "reader", False),
            ("legacy_symbol_subject", "xn--i-7iq.example", "i❤.example", "reader", False),
            ("legacy_hyphens", "ab--cd.example", "AB--CD.EXAMPLE", "reader", True),
            ("mixed_unicode_rule", "☃.faß.example", "xn--n3h.xn--fa-hia.example", "reader", False),
            ("mixed_ascii_rule", "xn--n3h.xn--fa-hia.example", "☃.faß.example", "reader", False),
            ("mixed_distinct_domain", "☃.faß.example", "☃.fass.example", "reader", False, False),
            ("hidden_unicode_rule", "क्ष.example", "xn--11b2ezcw70k.example", "reader", False),
            ("hidden_ascii_rule", "xn--11b2ezc.example", "xn--11b2ezcw70k.example", "reader", False),
            ("uppercase_rule", "ΟΣ-1.example", "xn---1-ibcq.example", "reader", False),
            ("uppercase_subject", "xn---1-ibcq.example", "ΟΣ-1.example", "reader", False),
            ("uppercase_both", "ΟΣ-1.example", "ΟΣ-1.example", "reader", True),
            ("legacy_case_rule", "ος-1.example", "ΟΣ-1.example", "reader", True),
            ("legacy_case_subject", "ΟΣ-1.example", "ος-1.example", "reader", True),
            ("distinct_final_sigma", "xn---1-ibcq.example", "ος-1.example", "reader", False, False),
            ("root_dot_rule", "example.com.", "example.com", "reader", False, True, ("email_domain",)),
            ("root_dot_subject", "example.com", "example.com.", "reader", False),
            ("mapped_gmail_rule", "ｇｍａｉｌ.com", "gmail.com", "first.last", False),
            ("mapped_googlemail_rule", "ｇｏｏｇｌｅｍａｉｌ.com", "googlemail.com", "first.last", False),
            ("mapped_gmail_subject", "ｇｍａｉｌ.com", "ｇｍａｉｌ.com", "first.last", True),
            ("unicode_tld", "example.éa", "example.xn--a-9fa", "reader", False),
        ]
    )
    def test_strict_blocks_match_both_idna_spellings(
        self,
        _name: str,
        rule_domain: str,
        subject_domain: str,
        local: str,
        legacy_match: bool,
        strict_match: bool = True,
        targets: tuple[str, ...] = ("email_domain", "email", "email_root"),
    ) -> None:
        subject = SubjectInput(email=f"{local}@{subject_domain}")
        seed_rules()
        with enforcing("app"):
            assert not access_refused_strict(subject, Surface.ACCOUNT, call_site="strict_test")
        for target in targets:
            with self.subTest(target=target), enforcing("app"):
                value = rule_domain if target == "email_domain" else f"{local}@{rule_domain}"
                seed_rules(block_rule(targetType=target, targetValue=value))
                assert access_refused_strict(subject, Surface.ACCOUNT, call_site="strict_test") is strict_match
                assert not access_refused_strict(
                    SubjectInput(email="reader@unrelated.example"), Surface.ACCOUNT, call_site="strict_test"
                )
                assert access_refused(subject, Surface.APP, call_site="legacy_test") is legacy_match
        seed_rules(exempt_rule(targetType="email_domain", targetValue=rule_domain))
        assert is_email_code_exempt(subject.email or "") is legacy_match

    @parameterized.expand(
        [
            ("reader@b*cher.example", ("bücher.example", "xn--bcher-kva.example")),
            ("reader@xn--bcher*.example", ("bücher.example", "xn--bcher-kva.example")),
            ("reader@xn---1-ibcq*.example", ("ΟΣ-1.example", "xn---1-ibcq.example")),
        ]
    )
    def test_strict_idna_matching_keeps_original_glob_matches(self, pattern: str, domains: tuple[str, ...]) -> None:
        seed_rules(block_rule(targetType="email_pattern", targetValue=pattern))
        with enforcing("app"):
            for domain in domains:
                with self.subTest(domain=domain):
                    assert access_refused_strict(
                        SubjectInput(email=f"reader@{domain}"), Surface.ACCOUNT, call_site="strict_test"
                    )

    def test_account_policy_does_not_claim_source_ip_enforcement(self) -> None:
        seed_rules(block_rule(targetType="ip", targetValue="198.18.0.0/24"))
        subject = SubjectInput(email="reader@example.com", ip="198.18.0.9")
        with enforcing("app"):
            assert access_refused_strict(subject, Surface.APP, call_site="strict_test")
            assert not access_refused_strict(subject, Surface.ACCOUNT, call_site="strict_test")
            seed_rules(block_rule(targetType="email", targetValue=subject.email))
            assert access_refused_strict(subject, Surface.ACCOUNT, call_site="strict_test")

    @parameterized.expand([("POSTHOG.COM", False), ("posthog。com", True), ("ｐｏｓｔｈｏｇ.com", True)])
    def test_strict_idna_matching_does_not_protect_a_lookalike_staff_domain(self, domain: str, blocked: bool) -> None:
        seed_rules(block_rule(targetType="everyone", targetValue=""))
        with enforcing("app"):
            subject = SubjectInput(email=f"reader@{domain}")
            assert access_refused_strict(subject, Surface.ACCOUNT, call_site="strict_test") is blocked
            assert access_refused(subject, Surface.APP, call_site="legacy_test") is blocked

    @parameterized.expand([("duplicate_id",), ("empty_id",), ("email",), ("email_root",), ("email_domain",)])
    def test_strict_access_rejects_unrepresentable_rules(self, case: str) -> None:
        if case == "duplicate_id":
            seed_rules(block_rule(id="same"), exempt_rule(id="same", targetValue="blocked@example.com"))
        elif case == "empty_id":
            seed_rules(block_rule(id=""))
        else:
            seed_rules(block_rule(targetType=case, targetValue=" "))
        with enforcing("app"), self.assertRaises(AccessPolicyUnavailable):
            access_refused_strict(SubjectInput(email="blocked@example.com"), Surface.APP, call_site="strict_test")

    @parameterized.expand(
        [
            ("signup", "signup", "asn", "AS64500", {Surface.SIGNUP}),
            ("invalid_signup_ip", "signup", "ip", "203.0.113.7/24", {Surface.SIGNUP}),
            ("gateway", "ai_gateway", "asn", "AS64500", {Surface.AI_GATEWAY}),
            ("email_code", "email_code", "asn", "AS64500", {Surface.EMAIL_CODE}),
            ("signup_risk", "signup_risk", "asn", "AS64500", {Surface.SIGNUP_RISK}),
            (
                "all_access",
                "all_access",
                "asn",
                "AS64500",
                {Surface.SIGNUP, Surface.APP, Surface.ACCOUNT, Surface.AI_GATEWAY},
            ),
            ("unknown_scope", "future_scope", "asn", "AS64500", set(Surface)),
            ("missing_scope", None, "asn", "AS64500", set(Surface)),
            ("malformed_scope", [], "asn", "AS64500", set(Surface)),
        ]
    )
    def test_strict_access_checks_rule_scope_on_cached_reads(
        self, _name: str, scope: object, target_type: str, target_value: str, unavailable: set[Surface]
    ) -> None:
        subject = SubjectInput(email="blocked@example.com")
        with (
            time_machine.travel("2026-09-17T12:00:00Z", tick=False) as frozen,
            enforcing(*(surface.value for surface in Surface)),
        ):
            seed_rules(block_rule(), block_rule(scope=scope, targetType=target_type, targetValue=target_value))
            for _ in range(2):
                for surface in (Surface.APP, *Surface, Surface.APP):
                    with self.subTest(surface=surface):
                        if surface in unavailable:
                            with self.assertRaises(AccessPolicyUnavailable):
                                access_refused_strict(subject, surface, call_site="strict_test")
                        else:
                            assert access_refused_strict(subject, surface, call_site="strict_test") is (
                                surface in {Surface.APP, Surface.ACCOUNT, Surface.SIGNUP, Surface.AI_GATEWAY}
                            )
                frozen.shift(snapshot.MEMO_TTL_SECONDS)
            assert access_refused(subject, Surface.APP, call_site="legacy_test")

    def test_damaged_same_version_retains_legacy_blocks_until_recovery(self) -> None:
        rule = block_rule()
        subject = SubjectInput(email="blocked@example.com")
        with time_machine.travel("2026-09-17T12:00:00Z", tick=False) as frozen, enforcing("app"):
            seed_rules(rule)
            assert access_refused_strict(subject, Surface.APP, call_site="strict_test")
            version = snapshot.stored_version()
            get_client().set(snapshot.SNAPSHOT_KEY, json.dumps({"version": version, "rules": ["damaged"]}))
            frozen.shift(snapshot.MEMO_TTL_SECONDS)
            assert access_refused_strict(subject, Surface.APP, call_site="strict_test")
            assert access_refused(subject, Surface.APP, call_site="legacy_test")
            get_client().set(snapshot.SNAPSHOT_KEY, json.dumps({"version": version, "rules": []}))
            frozen.shift(snapshot.MEMO_TTL_SECONDS)
            assert access_refused_strict(subject, Surface.APP, call_site="strict_test")
            assert access_refused(subject, Surface.APP, call_site="legacy_test")
            assert snapshot.stored_version() is None
            snapshot.reset_memo()
            with self.assertRaises(AccessPolicyUnavailable):
                access_refused_strict(subject, Surface.APP, call_site="strict_test")
            snapshot.write_snapshot("repaired", [])
            frozen.shift(snapshot.MEMO_TTL_SECONDS)
            assert not access_refused_strict(subject, Surface.APP, call_site="strict_test")
            assert not access_refused(subject, Surface.APP, call_site="legacy_test")

    def test_strict_access_does_not_allow_a_failed_decision(self) -> None:
        with patch("products.security.backend.facade.api.current_snapshot", side_effect=RuntimeError("boom")):
            with self.assertRaises(AccessPolicyUnavailable):
                access_refused_strict(SubjectInput(email="user@example.com"), Surface.APP, call_site="strict_test")

    def test_strict_access_accepts_challenge_rules_without_losing_account_blocks(self) -> None:
        seed_rules(
            block_rule(targetType="ip", targetValue="198.18.0.0/24", effect="challenge"),
            block_rule(targetValue="blocked@example.com"),
        )
        with enforcing("app"):
            assert not access_refused_strict(SubjectInput(ip="198.18.0.9"), Surface.APP, call_site="strict_test")
            assert access_refused_strict(
                SubjectInput(email="blocked@example.com"), Surface.APP, call_site="strict_test"
            )

    @parameterized.expand([("user_uuid",), ("organization_id",)])
    def test_strict_access_matches_canonical_uuid_targets(self, target_type: str) -> None:
        value = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        seed_rules(block_rule(targetType=target_type, targetValue=value.upper()))
        subject = SubjectInput(email="blocked@example.com", user_uuid=value, organization_ids=(value,))
        with enforcing("app"):
            assert access_refused_strict(subject, Surface.APP, call_site="strict_test")

    @parameterized.expand(
        [
            ("first.last@example.com", "first.last+mail@example.com"),
            ("firstlast@gmail.com", "first.last+mail@googlemail.com"),
        ]
    )
    def test_strict_access_matches_canonical_email_roots(self, root: str, address: str) -> None:
        seed_rules(block_rule(targetType="email_root", targetValue=root))
        with enforcing("app"):
            assert access_refused_strict(SubjectInput(email=address), Surface.APP, call_site="strict_test")

    def test_a_uuid_only_subject_is_resolved_before_the_posthog_check(self) -> None:
        staff = User.objects.create_and_join(self.organization, "staff@posthog.com", "password1234")
        seed_rules(block_rule(targetType="user_uuid", targetValue=str(staff.uuid)))
        assert decide(SubjectInput(user_uuid=str(staff.uuid)), Surface.APP).outcome == Outcome.ALLOW

    def test_decide_reports_the_rule(self) -> None:
        rule = block_rule(targetType="ip", targetValue="93.184.216.0/24")
        seed_rules(rule)
        decision = decide(SubjectInput(ip="93.184.216.7"), Surface.SIGNUP)
        assert (decision.outcome, decision.rule_id, decision.target_type) == (Outcome.BLOCK, rule["id"], "ip")
        assert decide(SubjectInput(ip="garbage"), Surface.SIGNUP).outcome == Outcome.ALLOW

    def test_email_code_exemption(self) -> None:
        seed_rules(exempt_rule(targetValue="mfa@example.com"))
        assert is_email_code_exempt("MFA@example.com") is True
        assert is_email_code_exempt("other@example.com") is False

    def test_signup_risk_exemption(self) -> None:
        seed_rules(exempt_rule(targetValue="trusted@example.org", scope="signup_risk"))
        assert is_signup_risk_exempt("Trusted@example.org") is True
        assert is_email_code_exempt("trusted@example.org") is False
        assert is_signup_risk_exempt("other@example.org") is False

    def test_signup_risk_exemption_fails_closed(self) -> None:
        with patch("products.security.backend.facade.api.current_snapshot", side_effect=RuntimeError("boom")):
            assert is_signup_risk_exempt("trusted@example.org") is False

    def test_email_code_exemption_fails_closed(self) -> None:
        with patch("products.security.backend.facade.api.current_snapshot", side_effect=RuntimeError("boom")):
            assert is_email_code_exempt("mfa@example.com") is False

    def test_access_refused_counts_every_decision_and_never_raises(self) -> None:
        user = User.objects.create_and_join(self.organization, "abuser@example.com", "password1234")
        seed_rules(block_rule(targetType="user_uuid", targetValue=str(user.uuid)))
        before = _would_block("test_site")
        blocked_before = _decisions("app", "test_site", "block")
        access_refused(SubjectInput(email=user.email, user_uuid=str(user.uuid)), Surface.APP, call_site="test_site")
        assert _would_block("test_site") == before + 1
        assert _decisions("app", "test_site", "block") == blocked_before + 1

        # An allow must be counted too. When no block rule matches, every decision is an
        # allow, so a counter that moved only on a block would have no series exactly when
        # there is nothing to block, which is the case it exists to distinguish.
        allowed_before = _decisions("app", "test_site", "allow")
        access_refused(SubjectInput(email="someone@example.com"), Surface.APP, call_site="test_site")
        assert _decisions("app", "test_site", "allow") == allowed_before + 1

        # A decision that raised is an error, not an evaluation, and must not be counted twice.
        allowed_before = _decisions("app", "test_site", "allow")
        with patch("products.security.backend.facade.api.current_snapshot", side_effect=RuntimeError("boom")):
            access_refused(SubjectInput(email=user.email), Surface.APP, call_site="test_site")
        assert _decisions("app", "test_site", "allow") == allowed_before

    @parameterized.expand(
        [
            ("email_code exempt", "email_code", "email_code", "listed@example.com", "exempt"),
            ("email_code allow", "email_code", "email_code", "other@example.com", "allow"),
            ("signup_risk exempt", "signup_risk", "signup_risk", "listed@example.com", "exempt"),
            ("signup_risk allow", "signup_risk", "signup_risk", "other@example.com", "allow"),
        ]
    )
    def test_exemption_checks_count_every_decision(
        self, _name: str, scope: str, surface: str, address: str, outcome: str
    ) -> None:
        # The exemption checks do not go through access_refused, so they need their own count
        # to show that they ran.
        seed_rules(exempt_rule(targetValue="listed@example.com", scope=scope))
        check = is_email_code_exempt if surface == "email_code" else is_signup_risk_exempt
        before = _decisions(surface, surface, outcome)
        check(address)
        assert _decisions(surface, surface, outcome) == before + 1

    @parameterized.expand(
        [
            ("surface enforced", ["app"], True, True),
            ("surface enforced, but this request is exempt", ["app"], False, False),
            ("another surface enforced", ["signup", "ai_gateway"], True, False),
            ("nothing enforced", [], True, False),
        ]
    )
    def test_access_refused_only_on_an_enforced_surface(
        self, _name: str, enforced: list[str], enforce: bool, expected: bool
    ) -> None:
        user = User.objects.create_and_join(self.organization, "abuser@example.com", "password1234")
        seed_rules(block_rule(targetType="user_uuid", targetValue=str(user.uuid)))
        refused_before, would_block_before = _refusals("refuse_site"), _would_block("refuse_site")

        with enforcing(*enforced):
            result = access_refused(
                SubjectInput(email=user.email, user_uuid=str(user.uuid)),
                Surface.APP,
                call_site="refuse_site",
                enforce=enforce,
            )

        assert result is expected
        assert _refusals("refuse_site") == refused_before + (1 if expected else 0)
        assert _would_block("refuse_site") == would_block_before + (0 if expected else 1)

    def test_access_refused_refuses_nobody_when_the_decision_fails(self) -> None:
        seed_rules(block_rule(targetValue="blocked@example.com"))
        with (
            enforcing("app"),
            patch("products.security.backend.facade.api.current_snapshot", side_effect=RuntimeError("boom")),
        ):
            assert (
                access_refused(SubjectInput(email="blocked@example.com"), Surface.APP, call_site="refuse_site") is False
            )

    @parameterized.expand([("gateway enforced", ["ai_gateway"], True), ("gateway in shadow", ["signup", "app"], False)])
    def test_gateway_credentials_are_revoked_only_while_the_gateway_is_enforced(
        self, _name: str, enforced: list[str], expected: bool
    ) -> None:
        seed_rules(block_rule(targetValue="abuser@example.com", scope="ai_gateway"))
        would_block_before = REGISTRY.get_sample_value(
            "posthog_security_access_would_block_total",
            {"surface": "ai_gateway", "call_site": "revoke_sweep", "target_type": "email"},
        )

        with enforcing(*enforced):
            assert gateway_credentials_revoked(SubjectInput(email="abuser@example.com")) is expected

        # The sweep re-reads every credential every few minutes, so a would-block from it would
        # swamp the shadow data the flip depends on.
        assert (
            REGISTRY.get_sample_value(
                "posthog_security_access_would_block_total",
                {"surface": "ai_gateway", "call_site": "revoke_sweep", "target_type": "email"},
            )
            == would_block_before
        )

    @parameterized.expand(
        [
            ("payload turns the surface on", {"signup": True}, True),
            ("payload arrives as JSON text", '{"signup": true}', True),
            ("payload leaves the surface off", {"signup": False, "app": True}, False),
            ("a truthy value that is not true", {"signup": "false"}, False),
            ("no payload, or no definitions yet", None, False),
            ("payload that is not an object", '["signup"]', False),
        ]
    )
    def test_is_enforced_reads_only_a_literal_true_from_the_flag_payload(
        self, _name: str, payload: object, expected: bool
    ) -> None:
        with patch(
            "products.security.backend.logic.enforcement.posthoganalytics.get_feature_flag_payload",
            return_value=payload,
        ):
            assert is_enforced(Surface.SIGNUP) is expected

    def test_is_enforced_leaves_the_surface_logging_only_when_the_flag_cannot_be_read(self) -> None:
        with patch(
            "products.security.backend.logic.enforcement.posthoganalytics.get_feature_flag_payload",
            side_effect=RuntimeError("definitions unavailable"),
        ):
            assert is_enforced(Surface.SIGNUP) is False
