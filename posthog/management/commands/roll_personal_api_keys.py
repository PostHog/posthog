import re
import argparse
from collections import Counter
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.utils import timezone

from posthog.api.personal_api_key import roll_personal_api_key_and_notify, rolled_since
from posthog.api.secret_revocation import NON_PERSONAL_SECRET_PREFIXES
from posthog.email import is_email_available
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.utils import PERSONAL_API_KEY_PREFIX, mask_key_value

KEY_VALUE_PREFIXES = (PERSONAL_API_KEY_PREFIX, *NON_PERSONAL_SECRET_PREFIXES)
# argparse quotes the arguments it cannot parse. A key value pasted among the ids can start with "-",
# so argparse reads it as an option and would print it in the error.
KEY_SHAPED_ARGUMENT = re.compile(r"[A-Za-z0-9_-]{20,}")


class Outcome(StrEnum):
    WOULD_ROLL = "would roll"
    ROLLED = "rolled"
    SKIPPED = "skipped"
    NOT_FOUND = "not found"
    EMAIL_FAILED = "email failed"


def _aware_datetime(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"not an ISO 8601 datetime: {value}") from error
    if parsed.tzinfo is None:
        raise argparse.ArgumentTypeError(f"add a UTC offset, for example {value}+00:00")
    return parsed


def _without_key_values(message: str) -> str:
    redacted = KEY_SHAPED_ARGUMENT.sub("<not shown>", message)
    if redacted == message:
        return message
    return f'{redacted}. Ids that start with "-" go in --key-ids-file.'


class KeyValueSafeCommandParser(CommandParser):
    def error(self, message: str) -> Any:
        return super().error(_without_key_values(message))


def planned_outcome(key: PersonalAPIKey | None, skip_rolled_since: datetime | None, live: bool) -> Outcome:
    if key is None:
        return Outcome.NOT_FOUND
    if rolled_since(key, skip_rolled_since):
        return Outcome.SKIPPED
    return Outcome.ROLLED if live else Outcome.WOULD_ROLL


class Command(BaseCommand):
    help = (
        "Roll personal API keys by PersonalAPIKey.id and email each owner. "
        "Dry run by default; pass --live to roll. Run it once in each region."
    )

    def create_parser(self, prog_name: str, subcommand: str, **kwargs: Any) -> CommandParser:
        parser = super().create_parser(prog_name, subcommand, **kwargs)
        # Django builds the parser, so the subclass that hides key values in errors is swapped in afterwards.
        parser.__class__ = KeyValueSafeCommandParser
        return parser

    def add_arguments(self, parser: CommandParser) -> None:
        targets = parser.add_mutually_exclusive_group(required=True)
        targets.add_argument(
            "--key-ids",
            nargs="+",
            help='PersonalAPIKey.id values, not key values or masks. Ids that start with "-" go in --key-ids-file.',
        )
        targets.add_argument("--key-ids-file", type=Path, help="File containing one PersonalAPIKey.id per line.")
        parser.add_argument(
            "--exposure-text",
            required=True,
            help='Replaces "was publicly exposed." in the email, after "Your personal API key <label> with value <mask>".',
        )
        parser.add_argument("--more-info", default="", help="Text added to the email after the exposure text.")
        parser.add_argument("--no-email", action="store_true", help="Roll the keys without emailing the owners.")
        parser.add_argument(
            "--skip-rolled-since",
            type=_aware_datetime,
            help="Skip keys whose last_rolled_at is at or after this ISO 8601 datetime, so a rerun does not roll twice.",
        )
        parser.add_argument("--live", action="store_true", help="Roll the keys. Without it, only report.")

    def _read_key_ids(self, values: list[str] | None, path: Path | None) -> list[str]:
        if path is not None:
            try:
                values = path.read_text().splitlines()
            except OSError as error:
                # The path is left out of the message because a key value can be pasted in its place.
                raise CommandError(f"Cannot read key id file: {error.strerror or type(error).__name__}.") from None
        key_ids = list(dict.fromkeys(value.strip() for value in values or [] if value.strip()))
        if not key_ids:
            raise CommandError("At least one key id is required.")
        for position, key_id in enumerate(key_ids, start=1):
            if key_id.startswith(KEY_VALUE_PREFIXES):
                raise CommandError(
                    f"Key id number {position} looks like a key value, not a PersonalAPIKey.id. Nothing changed."
                )
        return key_ids

    def _roll(
        self,
        key: PersonalAPIKey,
        exposure_text: str,
        more_info: str,
        notify: bool,
        skip_rolled_since: datetime | None,
    ) -> Outcome:
        started_at = timezone.now()
        try:
            rolled = roll_personal_api_key_and_notify(
                key,
                more_info,
                exposure_text=exposure_text,
                notify=notify,
                wait_for_delivery=True,
                skip_if_rolled_since=skip_rolled_since,
            )
        except PersonalAPIKey.DoesNotExist:
            return Outcome.NOT_FOUND
        except Exception as error:
            # The roll commits before the email is sent, so a roll committed during this call means the email failed.
            if not PersonalAPIKey.objects.filter(pk=key.pk, last_rolled_at__gte=started_at).exists():
                raise
            self.stderr.write(f"key_id={key.id}: rolled, but the email failed with {type(error).__name__}")
            return Outcome.EMAIL_FAILED
        return Outcome.ROLLED if rolled else Outcome.SKIPPED

    def handle(self, *args: Any, **options: Any) -> None:
        live: bool = options["live"]
        notify = not options["no_email"]
        exposure_text: str = options["exposure_text"].strip()
        more_info: str = options["more_info"].strip()
        skip_rolled_since: datetime | None = options["skip_rolled_since"]
        if not exposure_text:
            raise CommandError("--exposure-text must not be empty.")
        key_ids = self._read_key_ids(options["key_ids"], options["key_ids_file"])

        if notify and not is_email_available(with_absolute_urls=True):
            message = (
                "Email is not available on this instance, so no owner gets an email. Pass --no-email to roll anyway."
            )
            if live:
                raise CommandError(message)
            self.stdout.write(self.style.WARNING(message))

        region = settings.CLOUD_DEPLOYMENT or "LOCAL"
        self.stdout.write(
            f"Region: {region}. Mode: {'live' if live else 'dry run'}. Emails: {'on' if notify else 'off'}. "
            f"Key ids: {len(key_ids)}."
        )

        outcomes: Counter[Outcome] = Counter()
        for key_id in key_ids:
            key = PersonalAPIKey.objects.filter(pk=key_id).first()
            outcome = planned_outcome(key, skip_rolled_since, live)
            if key is None:
                # Masked because an unmatched input can be a legacy key value, which has no prefix to reject it by.
                masked_key_id = mask_key_value(key_id).encode("unicode_escape").decode("ascii")
                self.stdout.write(f"key_id={masked_key_id} outcome={outcome}")
            else:
                details = (
                    f"key_id={key.id} label={key.label!r} mask={key.mask_value} user_id={key.user_id} "
                    f"last_used_at={key.last_used_at} last_rolled_at={key.last_rolled_at}"
                )
                if outcome is Outcome.ROLLED:
                    outcome = self._roll(key, exposure_text, more_info, notify, skip_rolled_since)
                self.stdout.write(f"{details} outcome={outcome}")
            outcomes[outcome] += 1

        self.stdout.write("Summary: " + ", ".join(f"{outcome}={outcomes[outcome]}" for outcome in Outcome))
        if not live:
            self.stdout.write("Dry run: nothing changed. Pass --live to roll the keys.")
        if outcomes[Outcome.EMAIL_FAILED]:
            raise CommandError(
                f"{outcomes[Outcome.EMAIL_FAILED]} email(s) failed. Those keys are rolled. Tell their owners another way."
            )
