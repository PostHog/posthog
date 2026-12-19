from io import StringIO

from posthog.test.base import BaseTest

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection

from parameterized import parameterized

from posthog.models import Team
from posthog.models.project_secret_api_key import ProjectSecretAPIKey, RevokedTeamSecretToken
from posthog.models.utils import hash_key_value, mask_key_value


def _set_plaintext(team_id: int, token: str | None, backup: str | None = None) -> None:
    # The columns left the Django model in #146437; raw SQL is the only way to seed them.
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE posthog_team SET secret_api_token = %s, secret_api_token_backup = %s WHERE id = %s",
            [token, backup, team_id],
        )


def _read_plaintext(team_id: int) -> tuple[str | None, str | None]:
    with connection.cursor() as cursor:
        cursor.execute("SELECT secret_api_token, secret_api_token_backup FROM posthog_team WHERE id = %s", [team_id])
        return cursor.fetchone()


class TestNullOutLegacySecretTokens(BaseTest):
    def _mirror(self, team: Team, token: str, label: str = "Migrated legacy secret API key") -> None:
        ProjectSecretAPIKey.objects.create(
            team=team,
            label=label,
            secure_value=hash_key_value(token),
            mask_value=mask_key_value(token),
            scopes=["feature_flag:read"],
        )

    def _revoke(self, team: Team, token: str) -> None:
        RevokedTeamSecretToken(team=team, secure_value=hash_key_value(token)).save()

    @parameterized.expand(["mirror", "revocation"])
    def test_live_nulls_values_covered_by(self, coverage: str) -> None:
        token, backup = "phs_covered_token", "phs_covered_backup"
        if coverage == "mirror":
            self._mirror(self.team, token, "token mirror")
            self._mirror(self.team, backup, "backup mirror")
        else:
            self._revoke(self.team, token)
            self._revoke(self.team, backup)
        _set_plaintext(self.team.id, token, backup)

        other_team = Team.objects.create(organization=self.organization, name="Other team")
        self._mirror(other_team, "phs_other_token")
        _set_plaintext(other_team.id, "phs_other_token")

        out = StringIO()
        # batch_size=1 so the run also exercises the keyset pagination across teams.
        call_command("null_out_legacy_secret_tokens", "--live", batch_size=1, stdout=out)

        assert _read_plaintext(self.team.id) == (None, None)
        assert _read_plaintext(other_team.id) == (None, None)
        assert "skipped 0 uncovered value(s)" in out.getvalue()

    def test_uncovered_value_is_kept_and_reported(self) -> None:
        self._mirror(self.team, "phs_covered_token")
        _set_plaintext(self.team.id, "phs_covered_token", "phs_backup_without_mirror")

        out = StringIO()
        call_command("null_out_legacy_secret_tokens", "--live", stdout=out)

        assert _read_plaintext(self.team.id) == (None, "phs_backup_without_mirror")
        assert f"skipped team {self.team.id} secret_api_token_backup" in out.getvalue()

    def test_rejects_nonpositive_batch_size(self) -> None:
        self._mirror(self.team, "phs_covered_token")
        _set_plaintext(self.team.id, "phs_covered_token")

        with self.assertRaisesMessage(CommandError, "--batch-size must be positive"):
            call_command("null_out_legacy_secret_tokens", "--live", batch_size=0)

        assert _read_plaintext(self.team.id) == ("phs_covered_token", None)

    def test_dry_run_writes_nothing(self) -> None:
        self._mirror(self.team, "phs_covered_token")
        _set_plaintext(self.team.id, "phs_covered_token")

        out = StringIO()
        call_command("null_out_legacy_secret_tokens", stdout=out)

        assert _read_plaintext(self.team.id) == ("phs_covered_token", None)
        assert "Would null 1 token(s)" in out.getvalue()
        assert "Dry run" in out.getvalue()
