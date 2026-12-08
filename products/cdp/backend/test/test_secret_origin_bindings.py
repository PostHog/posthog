import json
from pathlib import Path
from typing import Any

import pytest
from posthog.test.base import BaseTest

from django.test import SimpleTestCase, override_settings

from parameterized import parameterized

from posthog.models import Team

from products.cdp.backend.models.secret_origin_binding import SecretOriginBinding
from products.cdp.backend.services.secret_origin_bindings import (
    SecretFingerprintKeysUnset,
    authorize_typed_secrets,
    secret_fingerprint,
    typed_secret_values,
)
from products.cdp.backend.validation import MASKED_SECRET_VALUE

# The plugin server checks the same file, so both runtimes find the same binding row.
VECTORS = json.loads((Path(__file__).parent / "secret_fingerprint_vectors.json").read_text())


class TestSecretFingerprint(SimpleTestCase):
    @parameterized.expand([(f"{v['key']}_{v['team_id']}_{i}", v) for i, v in enumerate(VECTORS)])
    def test_matches_the_shared_vector(self, _name: str, vector: dict[str, Any]) -> None:
        assert secret_fingerprint(vector["team_id"], vector["value"], vector["key"]) == vector["fingerprint"]


class TestTypedSecretValues(SimpleTestCase):
    @parameterized.expand(
        [
            ("typed_scalar", {"token": {"value": "new"}}, {"token": {"value": "new"}}, ["new"]),
            (
                "rotation_on_the_marker",
                {"token": {"secret": True, "value": "new"}},
                {"token": {"value": "new"}},
                ["new"],
            ),
            ("marker_resent", {"token": {"secret": True}}, {"token": {"value": "stored"}}, []),
            (
                "mask_resent",
                {"token": {"secret": True, "value": MASKED_SECRET_VALUE}},
                {"token": {"value": "stored"}},
                [],
            ),
            ("omitted_then_defaulted", {}, {"token": {"value": "default"}}, []),
            ("stored_differs_from_typed", {"token": {"value": "typed"}}, {"token": {"value": "other"}}, []),
            ("not_a_secret_input", {"url": {"value": "https://example.com"}}, {"token": {"value": "stored"}}, []),
            (
                "dictionary_typed_entries_only",
                {"headers": {"secret": True, "value": {"A": MASKED_SECRET_VALUE, "B": "b-new"}}},
                {"headers": {"value": {"A": "a-old", "B": "b-new"}}},
                ["b-new"],
            ),
        ]
    )
    def test_yields_only_what_the_request_typed(
        self, _name: str, submitted: dict, stored: dict, expected: list[str]
    ) -> None:
        assert list(typed_secret_values(submitted, stored)) == expected


class TestAuthorizeTypedSecrets(BaseTest):
    @parameterized.expand([("project_team", False), ("child_environment", True)])
    @override_settings(CDP_SECRET_FINGERPRINT_KEYS=["new-key", "old-key"])
    def test_reset_drops_the_row_under_a_retired_key(self, _name: str, child: bool) -> None:
        team = (
            Team.objects.create(organization=self.organization, parent_team=self.team, name="child")
            if child
            else self.team
        )
        # bulk_create, like the plugin server's raw insert, keeps the literal team id that save()
        # would rewrite to the parent.
        SecretOriginBinding.objects.unscoped().bulk_create(
            [
                SecretOriginBinding(
                    team_id=team.id,
                    fingerprint=secret_fingerprint(team.id, "token", "old-key"),
                    origins=["https://learned.example.com"],
                )
            ]
        )

        authorize_typed_secrets(team.id, ["token"], "hog_function:abc:2")

        rows = list(SecretOriginBinding.objects.unscoped().filter(team_id=team.id).values())
        assert [(r["fingerprint"], r["origins"], r["learn_version"]) for r in rows] == [
            (secret_fingerprint(team.id, "token", "new-key"), [], "hog_function:abc:2")
        ]

    @override_settings(CDP_SECRET_FINGERPRINT_KEYS=[])
    def test_refuses_to_save_a_typed_secret_without_a_key(self) -> None:
        with pytest.raises(SecretFingerprintKeysUnset):
            authorize_typed_secrets(self.team.id, ["token"], "hog_function:abc:2")

        assert not SecretOriginBinding.objects.unscoped().filter(team=self.team).exists()
