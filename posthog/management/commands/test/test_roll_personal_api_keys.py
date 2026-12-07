import html
import tempfile
from datetime import timedelta
from io import StringIO
from pathlib import Path

from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from django.utils import timezone

from kombu.exceptions import OperationalError
from parameterized import parameterized

from posthog.models.personal_api_key import PersonalAPIKey, find_personal_api_key
from posthog.models.utils import generate_random_token_personal, hash_key_value, mask_key_value
from posthog.tasks.test.utils_email_tests import mock_email_messages

EXPOSURE_TEXT = "was used by someone other than you."


@override_settings(EMAIL_HOST="fake_host", EMAIL_ENABLED=True)
@patch("posthog.tasks.email.EmailMessage")
class TestRollPersonalAPIKeys(BaseTest):
    def _key(self, **fields: object) -> tuple[PersonalAPIKey, str]:
        token = generate_random_token_personal()
        key = PersonalAPIKey.objects.create(
            **{
                "user": self.user,
                "label": "Leaked key",
                "secure_value": hash_key_value(token),
                "mask_value": mask_key_value(token),
                "scopes": ["*"],
                **fields,
            }
        )
        return key, token

    def _run(self, *args: str) -> str:
        out = StringIO()
        call_command("roll_personal_api_keys", "--exposure-text", EXPOSURE_TEXT, *args, stdout=out, stderr=StringIO())
        return out.getvalue()

    @parameterized.expand([("ids_as_arguments", False), ("ids_in_a_file", True)])
    def test_dry_run_changes_nothing_and_sends_nothing(
        self, MockEmailMessage: MagicMock, _name: str, from_file: bool
    ) -> None:
        mocked_email_messages = mock_email_messages(MockEmailMessage)
        key, token = self._key()
        with tempfile.TemporaryDirectory() as directory:
            ids_file = Path(directory) / "key_ids.txt"
            ids_file.write_text(f"\n  {key.id}  \n\n")
            output = self._run(*(["--key-ids-file", str(ids_file)] if from_file else ["--key-ids", key.id]))

        assert f"key_id={key.id} label='Leaked key' mask={key.mask_value} user_id={self.user.id}" in output
        assert "outcome=would roll" in output
        assert find_personal_api_key(token) is not None
        assert PersonalAPIKey.objects.get(pk=key.pk).last_rolled_at is None
        assert mocked_email_messages == []

    @parameterized.expand([("with_email", [], 1), ("no_email", ["--no-email"], 0)])
    def test_live_run_rolls_keys_and_reports_unknown_ids(
        self, MockEmailMessage: MagicMock, _name: str, extra_args: list[str], expected_emails: int
    ) -> None:
        mocked_email_messages = mock_email_messages(MockEmailMessage)
        key, token = self._key()

        output = self._run("--key-ids", key.id, "not-in-this-region", "--live", *extra_args)

        rolled = PersonalAPIKey.objects.get(pk=key.pk)
        assert find_personal_api_key(token) is None
        assert rolled.secure_value != key.secure_value
        assert rolled.mask_value != key.mask_value
        assert rolled.last_rolled_at is not None
        assert f"key_id={key.id} " in output and "outcome=rolled" in output
        assert "key_id=not-in-this-region outcome=not found" in output
        assert len(mocked_email_messages) == expected_emails
        if expected_emails:
            body = html.unescape(mocked_email_messages[0].html_body)
            assert f"{key.mask_value}</strong> {EXPOSURE_TEXT}" in body
            assert "publicly exposed" not in body

    def test_skip_rolled_since_skips_keys_rolled_at_or_after_the_time(self, MockEmailMessage: MagicMock) -> None:
        mocked_email_messages = mock_email_messages(MockEmailMessage)
        since = timezone.now() - timedelta(hours=1)
        already_rolled, _ = self._key(last_rolled_at=since)
        rolled_before, _ = self._key(last_rolled_at=since - timedelta(minutes=1))

        output = self._run(
            "--key-ids", already_rolled.id, rolled_before.id, "--skip-rolled-since", since.isoformat(), "--live"
        )

        assert PersonalAPIKey.objects.get(pk=already_rolled.pk).secure_value == already_rolled.secure_value
        assert PersonalAPIKey.objects.get(pk=rolled_before.pk).secure_value != rolled_before.secure_value
        assert "rolled=1, skipped=1" in output
        assert len(mocked_email_messages) == 1

    @patch("posthog.api.personal_api_key.send_personal_api_key_exposed")
    def test_an_email_failure_keeps_the_roll_continues_and_fails_the_command(
        self, send_email: MagicMock, MockEmailMessage: MagicMock
    ) -> None:
        send_email.side_effect = [OperationalError("broker unavailable"), None]
        keys = [self._key(label=f"Key {index}")[0] for index in range(2)]
        out = StringIO()

        with self.assertRaisesMessage(CommandError, "1 email(s) failed"):
            call_command(
                "roll_personal_api_keys",
                "--exposure-text",
                EXPOSURE_TEXT,
                "--key-ids",
                *[key.id for key in keys],
                "--live",
                stdout=out,
                stderr=StringIO(),
            )

        assert not PersonalAPIKey.objects.filter(secure_value__in=[key.secure_value for key in keys]).exists()
        assert send_email.call_count == 2
        assert "rolled=1, skipped=0, not found=0, email failed=1" in out.getvalue()

    @override_settings(EMAIL_ENABLED=False)
    def test_a_live_run_refuses_to_start_when_email_is_unavailable(self, MockEmailMessage: MagicMock) -> None:
        key, token = self._key()

        with self.assertRaisesMessage(CommandError, "Email is not available"):
            self._run("--key-ids", key.id, "--live")

        assert find_personal_api_key(token) is not None
