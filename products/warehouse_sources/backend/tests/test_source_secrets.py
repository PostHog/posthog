import uuid

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized

from products.warehouse_sources.backend.logic.source_inputs import SourceInputsStore
from products.warehouse_sources.backend.logic.source_secrets import (
    redact_error_message,
    source_secret_values,
    source_secret_values_by_source,
)
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource


class TestRedactErrorMessage(SimpleTestCase):
    @parameterized.expand(
        [
            ("stored_secret", "login failed for key sk_test_1234", {"sk_test_1234"}, "login failed for key ***"),
            ("longer_secret_masked_whole", "token abcd1234 rejected", {"abcd", "abcd1234"}, "token *** rejected"),
            (
                "url_userinfo",
                "cannot reach postgres://app:hunter22@db.example.com",
                set(),
                "cannot reach postgres://app:***@db.example.com",
            ),
            (
                "query_param",
                "GET https://api.example.com/x?api_key=k123&page=2",
                set(),
                "GET https://api.example.com/x?api_key=***&page=2",
            ),
            ("json_pair", 'body {"password": "hunter22"}', set(), 'body {"password": "***"}'),
            ("bearer_header", "sent Bearer eyJhbGciOiJIUzI1NiJ9.x", set(), "sent Bearer ***"),
            ("nothing_to_mask", "permission denied for table users", {"hunter22"}, "permission denied for table users"),
            ("short_secret_as_a_word", "password abc rejected", {"abc"}, "password *** rejected"),
            ("short_secret_not_inside_words", "connection failed", {"a"}, "connection failed"),
            ("short_secret_matching_a_param_name", "GET /x?api_key=abcdef123456", {"key"}, "GET /x?api_***=***"),
        ]
    )
    def test_masks_credentials(self, _name: str, message: str, secrets: set[str], expected: str) -> None:
        assert redact_error_message(message, secrets) == expected

    def test_masks_anywhere_values_inside_words(self) -> None:
        assert redact_error_message("GET /v1/a1bXYZ/items", set(), masked_anywhere={"a1b"}) == "GET /v1/***XYZ/items"

    @parameterized.expand([("none", None), ("empty", "")])
    def test_passes_empty_messages_through(self, _name: str, message: str | None) -> None:
        assert redact_error_message(message, {"hunter22"}) == message


class TestSourceSecretValues(SimpleTestCase):
    @parameterized.expand(
        [
            ("declared_password_field", "Postgres", {"host": "db.example.com", "password": "hunter22"}, {"hunter22"}),
            (
                "secret_named_key",
                "Postgres",
                {"host": "db.example.com", "nested": {"api_key": "k-123456"}},
                {"k-123456"},
            ),
            (
                "connection_string_password",
                "Postgres",
                {"connection_string": "postgres://app:hunter22@db.example.com"},
                {"postgres://app:hunter22@db.example.com", "hunter22"},
            ),
            (
                "unknown_source_type_uses_key_names",
                "NotASource",
                {"token": "tok-123456", "region": "us-east-1"},
                {"tok-123456"},
            ),
            ("short_declared_secret_kept", "Postgres", {"password": "abc"}, {"abc"}),
            ("short_guessed_secret_skipped", "NotASource", {"token": "abc"}, set()),
        ]
    )
    def test_collects_stored_secrets(self, _name: str, source_type: str, inputs: dict, expected: set[str]) -> None:
        assert source_secret_values(source_type, inputs) == frozenset(expected)


class TestSourceSecretValuesBySource(BaseTest):
    def _source(self, **fields) -> ExternalDataSource:
        return ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            status="Completed",
            source_type="Postgres",
            **fields,
        )

    def test_reads_each_source_and_leaves_out_unreadable_inputs(self) -> None:
        readable = self._source()
        SourceInputsStore.assign(readable, {"host": "db.example.com", "password": "hunter22"})
        readable.save()
        unreadable = self._source(job_inputs="not json")

        secrets = source_secret_values_by_source([readable, unreadable])

        assert secrets == {readable.id: frozenset({"hunter22"})}

    def test_falls_back_to_a_single_load_when_the_batch_drops_a_source(self) -> None:
        source = self._source()
        SourceInputsStore.assign(source, {"host": "db.example.com", "password": "hunter22"})
        source.save()

        with patch.object(SourceInputsStore, "load_many", return_value={}):
            secrets = source_secret_values_by_source([source])

        assert secrets == {source.id: frozenset({"hunter22"})}
