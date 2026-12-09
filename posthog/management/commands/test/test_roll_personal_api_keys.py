import tempfile
from collections.abc import Sequence
from datetime import timedelta
from io import StringIO
from pathlib import Path

from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.core import mail
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.core.mail.backends.locmem import EmailBackend
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from django.utils import timezone

from parameterized import parameterized

from posthog.models import User
from posthog.models.personal_api_key import PersonalAPIKey, find_personal_api_key
from posthog.models.utils import generate_random_token, generate_random_token_personal, hash_key_value, mask_key_value

EXPOSURE_TEXT = "was used by someone other than you."
REJECTED_EMAIL = "rejected-owner@example.com"


class RejectingEmailBackend(EmailBackend):
    def send_messages(self, messages: Sequence[EmailMessage]) -> int:
        if any(REJECTED_EMAIL in message.to for message in messages):
            return 0
        return super().send_messages(messages)


@override_settings(EMAIL_HOST="localhost", EMAIL_ENABLED=True)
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

    def _run(self, *args: str, stdout: StringIO | None = None) -> str:
        out = stdout or StringIO()
        call_command("roll_personal_api_keys", "--exposure-text", EXPOSURE_TEXT, *args, stdout=out, stderr=StringIO())
        return out.getvalue()

    @parameterized.expand([("ids_as_arguments", False), ("ids_in_a_file", True)])
    def test_dry_run_changes_nothing_and_sends_nothing(self, _name: str, from_file: bool) -> None:
        key, token = self._key()
        with tempfile.TemporaryDirectory() as directory:
            ids_file = Path(directory) / "key_ids.txt"
            ids_file.write_text(f"\n  {key.id}  \n\n")
            output = self._run(*(["--key-ids-file", str(ids_file)] if from_file else ["--key-ids", key.id]))

        assert f"key_id={key.id} label='Leaked key' mask={key.mask_value} user_id={self.user.id}" in output
        assert "outcome=would roll" in output
        assert find_personal_api_key(token) is not None
        assert PersonalAPIKey.objects.get(pk=key.pk).last_rolled_at is None
        assert mail.outbox == []

    @parameterized.expand([("with_email", [], 1), ("no_email", ["--no-email"], 0)])
    def test_live_run_rolls_keys_and_reports_unknown_ids(
        self, _name: str, extra_args: list[str], expected_emails: int
    ) -> None:
        key, token = self._key()

        output = self._run("--key-ids", key.id, "not-in-this-region", "--live", *extra_args)

        rolled = PersonalAPIKey.objects.get(pk=key.pk)
        assert find_personal_api_key(token) is None
        assert rolled.secure_value != key.secure_value
        assert rolled.mask_value != key.mask_value
        assert rolled.last_rolled_at is not None
        assert f"key_id={key.id} " in output and "outcome=rolled" in output
        assert "key_id=not-...gion outcome=not found" in output
        assert len(mail.outbox) == expected_emails
        if expected_emails:
            sent = mail.outbox[0]
            assert isinstance(sent, EmailMultiAlternatives) and sent.to == [self.user.email]
            body = str(sent.alternatives[0][0])
            assert f"{key.mask_value}</strong> {EXPOSURE_TEXT}" in body
            assert "publicly exposed" not in body

    @override_settings(POSTHOG_TRANSACTIONAL_EMAIL_API_KEY="phs_test", POSTHOG_HOST="https://us.posthog.com")
    @patch("posthog.email._queue_workflows_email", return_value={"message_id": "message-id", "replayed": False})
    def test_live_run_sends_the_exposure_text_when_workflows_delivers_the_email(self, mock_queue: MagicMock) -> None:
        key, _ = self._key()

        output = self._run("--key-ids", key.id, "--live")

        assert "outcome=rolled" in output
        mock_queue.assert_called_once()
        content = mock_queue.call_args.kwargs["content"]
        # With a `template_id`, Workflows renders the template it holds, which cannot carry the text.
        assert "template_id" not in content
        assert content["template_key"] == "personal_api_key_rolled"
        assert f"{key.mask_value}</strong> {EXPOSURE_TEXT}" in content["html"]
        assert mail.outbox == []

    def test_skip_rolled_since_skips_keys_rolled_at_or_after_the_time(self) -> None:
        since = timezone.now() - timedelta(hours=1)
        already_rolled, _ = self._key(last_rolled_at=since)
        rolled_before, _ = self._key(last_rolled_at=since - timedelta(minutes=1))

        output = self._run(
            "--key-ids", already_rolled.id, rolled_before.id, "--skip-rolled-since", since.isoformat(), "--live"
        )

        assert PersonalAPIKey.objects.get(pk=already_rolled.pk).secure_value == already_rolled.secure_value
        assert PersonalAPIKey.objects.get(pk=rolled_before.pk).secure_value != rolled_before.secure_value
        assert "rolled=1, skipped=1" in output
        assert len(mail.outbox) == 1

    @override_settings(EMAIL_BACKEND=f"{__name__}.RejectingEmailBackend")
    def test_a_rejected_email_keeps_the_roll_continues_and_fails_the_command(self) -> None:
        rejected_owner = User.objects.create_and_join(self.organization, REJECTED_EMAIL, None)
        rejected_key, _ = self._key(user=rejected_owner)
        delivered_key, _ = self._key()
        out = StringIO()

        with self.assertRaisesMessage(CommandError, "1 email(s) failed"):
            self._run("--key-ids", rejected_key.id, delivered_key.id, "--live", stdout=out)

        for key in (rejected_key, delivered_key):
            assert PersonalAPIKey.objects.get(pk=key.pk).secure_value != key.secure_value
        assert [message.to for message in mail.outbox] == [[self.user.email]]
        assert "rolled=1, skipped=0, not found=0, email failed=1" in out.getvalue()

    @parameterized.expand(
        [
            ("prefixed_value", "--key-ids", None, "Key id number 2 looks like a key value"),
            ("legacy_value_starting_with_a_dash", "--key-ids", "-K", "unrecognized arguments"),
            ("legacy_value_starting_like_an_option", "--key-ids", "-v", "argument -v/--verbosity"),
            ("prefixed_value_as_the_file", "--key-ids-file", None, "Cannot read key id file"),
        ]
    )
    def test_a_key_value_passed_as_an_id_is_refused_without_printing_it(
        self, _name: str, option: str, legacy_start: str | None, reason: str
    ) -> None:
        key, token = self._key()
        value = token if legacy_start is None else legacy_start + generate_random_token()[len(legacy_start) :]
        ids = [key.id, value] if option == "--key-ids" else [value]
        out = StringIO()

        with self.assertRaises(CommandError) as raised:
            self._run(option, *ids, "--live", stdout=out)

        assert reason in str(raised.exception)
        assert value[len(legacy_start or "") :] not in str(raised.exception) + out.getvalue()
        assert find_personal_api_key(token) is not None

    @override_settings(EMAIL_ENABLED=False)
    def test_a_live_run_refuses_to_start_when_email_is_unavailable(self) -> None:
        key, token = self._key()

        with self.assertRaisesMessage(CommandError, "Email is not available"):
            self._run("--key-ids", key.id, "--live")

        assert find_personal_api_key(token) is not None
