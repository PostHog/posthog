import json
from collections import Counter
from typing import Any, NamedTuple

from django.apps import apps
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connections, router, transaction

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from posthog.helpers.encrypted_fields import EncryptedFieldMixin
from posthog.management.commands.audit_encrypted_field_keys import _EMPTY_MARKERS, _leaves, _looks_like_fernet_token

PRIMARY = "primary"
LEGACY = "legacy"
UNREADABLE = "unreadable"
PLAINTEXT = "plaintext"
EMPTY = "empty"
NOTHING_TO_REWRAP = (PRIMARY, UNREADABLE, PLAINTEXT, EMPTY)


class _Column(NamedTuple):
    db: str
    table: str
    column: str
    pk_column: str
    # Only EncryptedJSONField is a jsonb column with a token per leaf; the rest hold one text token.
    is_json: bool


class Command(BaseCommand):
    help = (
        "Re-encrypt every Django encrypted field with the primary key in ENCRYPTION_SALT_KEYS. Run after "
        "prepending a new key (keeping the old one in the list) and before dropping the old key. Rewraps each "
        "Fernet token in place, leaves plaintext alone, and skips any row holding a token no key can open. "
        "Prints rows per field by the oldest key they need. Includes soft-deleted rows. Dry run by default; idempotent."
    )

    def add_arguments(self, parser):
        parser.add_argument("--field", metavar="app_label.Model.field", help="Only this encrypted field")
        parser.add_argument("--batch-size", type=int, default=1000, help="Rows read per keyset batch")
        parser.add_argument("--live-run", action="store_true", help="Apply changes (default is dry run)")

    def handle(self, *args, **options):
        if not settings.ENCRYPTION_SALT_KEYS:
            raise CommandError("ENCRYPTION_SALT_KEYS is empty")
        # A fresh mixin, because each model field caches its ring. Salt keys come first, then SECRET_KEY-derived ones.
        self.fernets = [Fernet(key) for key in EncryptedFieldMixin().keys]
        self.ring = MultiFernet(self.fernets)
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

        live_run = options["live_run"]
        self.stdout.write(f"Starting reencrypt_encrypted_fields ({'LIVE RUN' if live_run else 'DRY RUN'})")
        for model, model_field in fields:
            self._rewrap_field(model, model_field, options["batch_size"], live_run)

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

    def _leaf_bucket(self, leaf: str) -> str:
        if leaf in _EMPTY_MARKERS:
            return EMPTY
        if not _looks_like_fernet_token(leaf):
            return PLAINTEXT
        for index, fernet in enumerate(self.fernets):
            try:
                fernet.decrypt(leaf.encode("utf-8"))
            except InvalidToken:
                continue
            if index == 0:
                return PRIMARY
            return f"key{index}" if index < self.salt_key_count else LEGACY
        return UNREADABLE

    def _row_bucket(self, value) -> str:
        # A row counts under the oldest key it needs, and one unreadable token holds the whole row back.
        buckets = {self._leaf_bucket(leaf) for leaf in _leaves(value)}
        for bucket in (UNREADABLE, LEGACY, *reversed(self.older_keys), PRIMARY, PLAINTEXT):
            if bucket in buckets:
                return bucket
        return EMPTY

    def _rotate(self, value):
        if isinstance(value, dict):
            return {key: self._rotate(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._rotate(item) for item in value]
        if isinstance(value, str) and _looks_like_fernet_token(value):
            return self.ring.rotate(value.encode("utf-8")).decode("utf-8")
        return value

    def _format(self, counts: Counter) -> str:
        return " ".join(
            f"{bucket}={counts[bucket]}" for bucket in (PRIMARY, *self.older_keys, LEGACY, UNREADABLE, PLAINTEXT, EMPTY)
        )
