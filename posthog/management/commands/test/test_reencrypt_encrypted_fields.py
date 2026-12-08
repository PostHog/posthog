import json
import base64
from io import StringIO
from typing import Any, cast

from posthog.test.base import BaseTest

from django.core.management import CommandError, call_command
from django.db import connections, router
from django.test import override_settings

from cryptography.fernet import Fernet
from parameterized import parameterized

from posthog.models.integration import Integration
from posthog.settings.access import DEFAULT_ENCRYPTION_SALT_KEY

from products.warehouse_sources.backend.facade.hogql import DataWarehouseCredential

PRIMARY_KEY = "n" * 32
OLD_KEY = "o" * 32
LOST_KEY = "l" * 32
INTEGRATION_FIELD = "posthog.Integration.sensitive_config"


def _fernet(raw_key: str) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(raw_key.encode("utf-8")))


def _token(raw_key: str, plaintext: str = "secret") -> str:
    return _fernet(raw_key).encrypt(plaintext.encode("utf-8")).decode("utf-8")


def _open(raw_key: str, token: str) -> str:
    return _fernet(raw_key).decrypt(token.encode("utf-8")).decode("utf-8")


@override_settings(ENCRYPTION_SALT_KEYS=[PRIMARY_KEY, OLD_KEY])
class TestReencryptEncryptedFields(BaseTest):
    def _column(self, model, field_name: str) -> tuple[Any, str, str, str]:
        connection = connections[router.db_for_write(model)]
        quote = connection.ops.quote_name
        column = cast(Any, model)._meta.get_field(field_name).column
        return connection, quote(model._meta.db_table), quote(column), quote(model._meta.pk.column)

    def _set_raw(self, model, field_name: str, pk: Any, raw: Any) -> None:
        connection, table, column, pk_column = self._column(model, field_name)
        is_json = isinstance(raw, dict)
        value = json.dumps(raw) if is_json else raw
        with connection.cursor() as cursor:
            cursor.execute(
                f"UPDATE {table} SET {column} = %s{'::jsonb' if is_json else ''} WHERE {pk_column} = %s", [value, pk]
            )

    def _get_raw(self, model, field_name: str, pk: Any) -> Any:
        connection, table, column, pk_column = self._column(model, field_name)
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT {column} FROM {table} WHERE {pk_column} = %s", [pk])
            raw = cursor.fetchone()[0]
        return json.loads(raw) if model is Integration and isinstance(raw, str) else raw

    def _integration(self, raw: dict) -> int:
        integration = Integration.objects.create(
            team=self.team, kind="slack", integration_id=f"reencrypt-{Integration.objects.count()}", errors=""
        )
        self._set_raw(Integration, "sensitive_config", integration.pk, raw)
        return integration.pk

    def _run(self, *args: str) -> str:
        out = StringIO()
        call_command("reencrypt_encrypted_fields", *args, stdout=out)
        return out.getvalue()

    def test_live_run_moves_old_key_rows_to_the_primary_key(self):
        integration_pk = self._integration(
            {
                "access_token": _token(OLD_KEY, "a"),
                "nested": {"refresh_token": _token(OLD_KEY, "r")},
                "scopes": ["read", ""],
            }
        )
        # A value saved again after a failed decrypt: the outer layer is on the primary key, the inner one is not.
        layered_pk = self._integration(
            {
                "access_token": _token(PRIMARY_KEY, _token(OLD_KEY, "l")),
                "binary": _fernet(OLD_KEY).encrypt(_fernet(OLD_KEY).encrypt(b"\xff")).decode("utf-8"),
            }
        )
        json_wrapped_pk = self._integration(
            {"access_token": _token(PRIMARY_KEY, json.dumps({"t": _token(OLD_KEY, "j")}))}
        )
        compact = json.dumps({"t": _token(PRIMARY_KEY, "c")}, separators=(",", ":"))
        compact_pk = self._integration({"access_token": _token(OLD_KEY, compact)})
        credential = DataWarehouseCredential.objects.create(team=self.team, access_key="x", access_secret="y")
        self._set_raw(DataWarehouseCredential, "access_key", credential.pk, _token(OLD_KEY, "k"))

        output = self._run("--live-run", "--field", INTEGRATION_FIELD)
        self._run("--live-run", "--field", "warehouse_sources.DataWarehouseCredential.access_key")

        raw = self._get_raw(Integration, "sensitive_config", integration_pk)
        assert _open(PRIMARY_KEY, raw["access_token"]) == "a"
        assert _open(PRIMARY_KEY, raw["nested"]["refresh_token"]) == "r"
        assert raw["scopes"] == ["read", ""]
        layered = self._get_raw(Integration, "sensitive_config", layered_pk)
        assert _open(PRIMARY_KEY, _open(PRIMARY_KEY, layered["access_token"])) == "l"
        primary = _fernet(PRIMARY_KEY)
        assert primary.decrypt(primary.decrypt(layered["binary"].encode("utf-8"))) == b"\xff"
        assert _open(PRIMARY_KEY, self._get_raw(DataWarehouseCredential, "access_key", credential.pk)) == "k"
        json_wrapped = json.loads(
            _open(PRIMARY_KEY, self._get_raw(Integration, "sensitive_config", json_wrapped_pk)["access_token"])
        )
        assert _open(PRIMARY_KEY, json_wrapped["t"]) == "j"
        assert _open(PRIMARY_KEY, self._get_raw(Integration, "sensitive_config", compact_pk)["access_token"]) == compact
        assert "before: primary=0 key1=4" in output
        assert "after: primary=4 key1=0" in output

    def test_live_run_leaves_a_row_on_the_primary_key_untouched(self):
        raw = {"access_token": _token(PRIMARY_KEY)}
        pk = self._integration(raw)

        output = self._run("--live-run", "--field", INTEGRATION_FIELD)

        assert self._get_raw(Integration, "sensitive_config", pk) == raw
        assert "rewrapped=0" in output

    def test_live_run_moves_readable_tokens_and_leaves_a_token_no_key_can_open(self):
        unreadable = _token(LOST_KEY)
        pk = self._integration({"readable": _token(OLD_KEY, "r"), "unreadable": unreadable})
        wrapped = {"access_token": _token(PRIMARY_KEY, unreadable)}
        wrapped_pk = self._integration(wrapped)

        output = self._run("--live-run", "--field", INTEGRATION_FIELD)

        raw = self._get_raw(Integration, "sensitive_config", pk)
        assert _open(PRIMARY_KEY, raw["readable"]) == "r"
        assert raw["unreadable"] == unreadable
        assert self._get_raw(Integration, "sensitive_config", wrapped_pk) == wrapped
        assert "after: primary=0 key1=0 legacy=0 unreadable=2" in output

    @parameterized.expand(
        [
            ("batch_size_that_scans_nothing", [PRIMARY_KEY, OLD_KEY], ["--batch-size", "0"], "--batch-size", False),
            (
                "batch_size_too_large_for_memory",
                [PRIMARY_KEY, OLD_KEY],
                ["--batch-size", "10001"],
                "--batch-size",
                False,
            ),
            (
                "public_default_key_as_primary",
                [DEFAULT_ENCRYPTION_SALT_KEY, OLD_KEY],
                ["--live-run"],
                "public default",
                False,
            ),
            (
                "field_whose_table_is_missing",
                [PRIMARY_KEY, OLD_KEY],
                ["--field", "warehouse_sources.DataWarehouseCredential.access_key"],
                "1 field(s) failed: warehouse_sources.DataWarehouseCredential.access_key",
                True,
            ),
        ]
    )
    def test_refuses_a_run_that_would_mislead_or_downgrade(self, _name, keys, args, message, hide_table):
        if hide_table:
            connection, table, _, _ = self._column(DataWarehouseCredential, "access_key")
            with connection.cursor() as cursor:
                cursor.execute(f"ALTER TABLE {table} RENAME TO hidden_for_test")
        with override_settings(ENCRYPTION_SALT_KEYS=keys):
            with self.assertRaisesMessage(CommandError, message):
                self._run(*args)

    def test_dry_run_writes_nothing(self):
        raw = {"access_token": _token(OLD_KEY)}
        pk = self._integration(raw)

        output = self._run("--field", INTEGRATION_FIELD)

        assert self._get_raw(Integration, "sensitive_config", pk) == raw
        assert "would_rewrap=1" in output
