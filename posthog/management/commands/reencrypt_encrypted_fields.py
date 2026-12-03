import json
from collections import Counter
from typing import Any, NamedTuple

from django.apps import apps
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connections, router, transaction

from cryptography.fernet import Fernet, InvalidToken

from posthog.helpers.encrypted_fields import EncryptedFieldMixin
from posthog.management.commands.audit_encrypted_field_keys import _EMPTY_MARKERS, _leaves, _looks_like_fernet_token

PRIMARY = "primary"
LEGACY = "legacy"
UNREADABLE = "unreadable"
PLAINTEXT = "plaintext"
EMPTY = "empty"
NOTHING_TO_REWRAP = (PRIMARY, UNREADABLE, PLAINTEXT, EMPTY)
MAX_BATCH_SIZE = 10_000


class _Column(NamedTuple):
    db: str
    table: str
    column: str
    pk_column: str
    # Only EncryptedJSONField is a jsonb column with a token per leaf; the rest hold one text token.
    is_json: bool


class Command(BaseCommand):
    help = (
        "Re-encrypt every Django encrypted field with the primary key in ENCRYPTION_SALT_KEYS. Run once every "
        "process runs with a new key prepended (keeping the old one in the list), and before dropping the old key. "
        "The counts cover Django encrypted columns only, not other users of these keys. Rewraps each "
        "Fernet token in place, every nested layer included, and leaves plaintext and tokens no key can open alone. "
        "Prints rows per field by the oldest key they need. Includes soft-deleted rows. Dry run by default; idempotent. "
        "Raw writes fire no save signals, so after a live run that changes posthog.Integration rows, run "
        "reconcile_integrations_with_service --repair for each kind to resync the credentials service copies."
    )

    def add_arguments(self, parser):
        parser.add_argument("--field", metavar="app_label.Model.field", help="Only this encrypted field")
        parser.add_argument("--batch-size", type=int, default=1000, help="Rows read per keyset batch")
        parser.add_argument("--live-run", action="store_true", help="Apply changes (default is dry run)")

    def handle(self, *args, **options):
        if not settings.ENCRYPTION_SALT_KEYS:
            raise CommandError("ENCRYPTION_SALT_KEYS is empty")
        if not 1 <= options["batch_size"] <= MAX_BATCH_SIZE:
            raise CommandError(f"--batch-size must be between 1 and {MAX_BATCH_SIZE}")
        live_run = options["live_run"]
        if live_run and settings.ENCRYPTION_SALT_KEYS[0] == settings.DEFAULT_ENCRYPTION_SALT_KEY:
            raise CommandError(
                "The primary ENCRYPTION_SALT_KEYS entry is the public default key; set a private one first"
            )
        # A fresh mixin, because each model field caches its ring. Salt keys come first, then SECRET_KEY-derived ones.
        self.fernets = [Fernet(key) for key in EncryptedFieldMixin().keys]
        self.salt_key_count = len(settings.ENCRYPTION_SALT_KEYS)
        self.older_keys = [f"key{i}" for i in range(1, self.salt_key_count)]

        fields = [
            (model, model_field)
            for model in apps.get_models()
            if not model._meta.proxy
            for model_field in model._meta.concrete_fields
            if isinstance(model_field, EncryptedFieldMixin)
            and options["field"] in (None, self._label(model, model_field))
        ]
        if not fields:
            raise CommandError(f"No encrypted field matches {options['field']!r}")

        self.stdout.write(f"Starting reencrypt_encrypted_fields ({'LIVE RUN' if live_run else 'DRY RUN'})")
        failed = []
        for model, model_field in fields:
            # One field's error, such as a table missing on a partly migrated database, must not stop the others.
            try:
                self._rewrap_field(model, model_field, options["batch_size"], live_run)
            except Exception as error:
                failed.append(self._label(model, model_field))
                self.stderr.write(f"{failed[-1]}: error: {error}")
        if failed:
            raise CommandError(f"{len(failed)} field(s) failed: {', '.join(failed)}")

    @staticmethod
    def _label(model, model_field) -> str:
        return f"{model._meta.app_label}.{model.__name__}.{model_field.name}"

    def _rewrap_field(self, model, model_field, batch_size: int, live_run: bool) -> None:
        db = router.db_for_write(model)
        quote = connections[db].ops.quote_name
        # Raw SQL, not the ORM: the field would encrypt the stored tokens again, and no save signals fire.
        target = _Column(
            db,
            quote(model._meta.db_table),
            quote(model_field.column),
            quote(model._meta.pk.column),
            model_field.get_internal_type() == "JSONField",
        )

        before: Counter[str] = Counter()
        stale = rewrapped = 0
        for pk, value in self._iter_rows(target, batch_size):
            bucket = self._row_bucket(value)
            before[bucket] += 1
            if bucket not in NOTHING_TO_REWRAP:
                stale += 1
                if live_run:
                    rewrapped += self._rewrap_row(target, pk)

        line = f"{self._label(model, model_field)}: before: {self._format(before)}"
        if live_run:
            after = Counter(self._row_bucket(value) for _, value in self._iter_rows(target, batch_size))
            line += f" rewrapped={rewrapped} after: {self._format(after)}"
        else:
            line += f" would_rewrap={stale}"
        self.stdout.write(line)

    def _rewrap_row(self, t: _Column, pk: Any) -> int:
        # Re-read under the lock so a write that landed after the scan, such as an OAuth refresh, is not lost.
        with transaction.atomic(using=t.db), connections[t.db].cursor() as cursor:
            cursor.execute(f"SELECT {t.column} FROM {t.table} WHERE {t.pk_column} = %s FOR UPDATE", [pk])
            row = cursor.fetchone()
            value = self._decode(row[0], t.is_json) if row else None
            if self._row_bucket(value) in NOTHING_TO_REWRAP:
                return 0
            rotated = self._rotate(value)
            cursor.execute(
                f"UPDATE {t.table} SET {t.column} = %s{'::jsonb' if t.is_json else ''} WHERE {t.pk_column} = %s",
                [json.dumps(rotated) if t.is_json else rotated, pk],
            )
            return 1

    def _iter_rows(self, t: _Column, batch_size: int):
        select = f"SELECT {t.pk_column}, {t.column} FROM {t.table}"
        last_pk = None
        while True:
            with connections[t.db].cursor() as cursor:
                if last_pk is None:
                    cursor.execute(f"{select} ORDER BY {t.pk_column} LIMIT %s", [batch_size])
                else:
                    cursor.execute(
                        f"{select} WHERE {t.pk_column} > %s ORDER BY {t.pk_column} LIMIT %s", [last_pk, batch_size]
                    )
                rows = cursor.fetchall()
            if not rows:
                return
            for pk, raw in rows:
                yield pk, self._decode(raw, t.is_json)
            last_pk = rows[-1][0]

    @staticmethod
    def _decode(raw, is_json: bool):
        # A raw cursor hands jsonb back as a JSON string.
        return json.loads(raw) if is_json and isinstance(raw, str) else raw

    def _open(self, token: str) -> tuple[int, bytes] | None:
        for index, fernet in enumerate(self.fernets):
            try:
                return index, fernet.decrypt(token.encode("utf-8"))
            except InvalidToken:
                continue
        return None

    @staticmethod
    def _inner(plaintext: bytes):
        # The plaintext can be any bytes a user saved; only a UTF-8 token, or JSON holding tokens, is another layer.
        try:
            text = plaintext.decode("utf-8")
        except UnicodeDecodeError:
            return None
        if _looks_like_fernet_token(text):
            return text
        try:
            parsed = json.loads(text)
        except ValueError:
            return None
        if isinstance(parsed, (dict, list)) and any(_looks_like_fernet_token(leaf) for leaf in _leaves(parsed)):
            return parsed
        return None

    def _leaf_bucket(self, leaf: str) -> str:
        if leaf in _EMPTY_MARKERS:
            return EMPTY
        if not _looks_like_fernet_token(leaf):
            return PLAINTEXT
        opened = self._open(leaf)
        if opened is None:
            return UNREADABLE
        index = opened[0]
        outer = PRIMARY if index == 0 else f"key{index}" if index < self.salt_key_count else LEGACY
        # A value saved again after a failed decrypt wraps the stored tokens in a new one, so every layer needs its key.
        inner = self._inner(opened[1])
        return outer if inner is None else self._oldest({outer, self._row_bucket(inner)})

    def _row_bucket(self, value) -> str:
        return self._oldest({self._leaf_bucket(leaf) for leaf in _leaves(value)})

    def _oldest(self, buckets: set[str]) -> str:
        # An unreadable token only counts when nothing on an older key is left to rewrap.
        for bucket in (LEGACY, *reversed(self.older_keys), UNREADABLE, PRIMARY, PLAINTEXT):
            if bucket in buckets:
                return bucket
        return EMPTY

    def _rotate(self, value):
        if isinstance(value, dict):
            return {key: self._rotate(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._rotate(item) for item in value]
        if isinstance(value, str) and _looks_like_fernet_token(value):
            return self._rewrap_token(value)
        return value

    def _rewrap_token(self, token: str) -> str:
        opened = self._open(token)
        if opened is None or self._leaf_bucket(token) in NOTHING_TO_REWRAP:
            return token
        plaintext = opened[1]
        inner = self._inner(plaintext)
        if inner is not None and (rotated := self._rotate(inner)) != inner:
            plaintext = (rotated if isinstance(rotated, str) else json.dumps(rotated)).encode("utf-8")
        return self.fernets[0].encrypt(plaintext).decode("utf-8")

    def _format(self, counts: Counter) -> str:
        return " ".join(
            f"{bucket}={counts[bucket]}" for bucket in (PRIMARY, *self.older_keys, LEGACY, UNREADABLE, PLAINTEXT, EMPTY)
        )
