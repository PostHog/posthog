from argparse import ArgumentParser
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from posthog.models.project_secret_api_key import ProjectSecretAPIKey, RevokedTeamSecretToken
from posthog.models.utils import hash_key_value

BATCH_SIZE = 500

# Fixed statements per column instead of an interpolated column name, so all SQL in this
# command is a literal and only values travel as parameters.
_NULL_OUT_SQL = {
    "secret_api_token": "UPDATE posthog_team SET secret_api_token = NULL WHERE id = ANY(%s)",
    "secret_api_token_backup": "UPDATE posthog_team SET secret_api_token_backup = NULL WHERE id = ANY(%s)",
}


class Command(BaseCommand):
    help = (
        "Null out the legacy plaintext Team secret token columns (#63111). A value is only "
        "nulled when its hash already exists as a ProjectSecretAPIKey mirror or a revocation, "
        "so the command cannot destroy a credential that was not replaced. Dry run by default."
    )

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--live", action="store_true", help="Write the NULLs. Without it, only report.")
        parser.add_argument("--batch-size", type=int, default=BATCH_SIZE)

    def handle(self, *args: Any, **options: Any) -> None:
        live: bool = options["live"]
        batch_size: int = options["batch_size"]
        # LIMIT 0 returns no rows, which would report a successful run that inspected nothing.
        if batch_size < 1:
            raise CommandError("--batch-size must be positive")

        teams_seen = 0
        nulled = {"secret_api_token": 0, "secret_api_token_backup": 0}
        uncovered: list[tuple[int, str]] = []
        last_id = 0

        while True:
            # The columns left the Django model in #146437, so raw SQL is the only reader left.
            # Nothing writes these columns anymore (the rotation endpoints are gone), so no lock is needed.
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT id, secret_api_token, secret_api_token_backup
                    FROM posthog_team
                    WHERE id > %s
                      AND (COALESCE(secret_api_token, '') <> '' OR COALESCE(secret_api_token_backup, '') <> '')
                    ORDER BY id
                    LIMIT %s
                    """,
                    [last_id, batch_size],
                )
                rows = cursor.fetchall()
            if not rows:
                break
            last_id = rows[-1][0]
            teams_seen += len(rows)

            values: dict[tuple[int, str], str] = {}
            for team_id, token, backup in rows:
                if token:
                    values[(team_id, "secret_api_token")] = hash_key_value(token)
                if backup:
                    values[(team_id, "secret_api_token_backup")] = hash_key_value(backup)

            hashes = set(values.values())
            covered = set(
                ProjectSecretAPIKey.objects.filter(secure_value__in=hashes).values_list("secure_value", flat=True)
            )
            # A revocation invalidates the hash globally, so match without team scope, the
            # same criterion the 1394 backfill used.
            covered |= set(
                RevokedTeamSecretToken.objects.unscoped()
                .filter(secure_value__in=hashes)
                .values_list("secure_value", flat=True)
            )

            to_null: dict[str, list[int]] = {"secret_api_token": [], "secret_api_token_backup": []}
            for (team_id, column), secure_value in values.items():
                if secure_value in covered:
                    to_null[column].append(team_id)
                else:
                    uncovered.append((team_id, column))

            for column, team_ids in to_null.items():
                if not team_ids:
                    continue
                if live:
                    with connection.cursor() as cursor:
                        cursor.execute(_NULL_OUT_SQL[column], [team_ids])
                nulled[column] += len(team_ids)

            verb = "nulled" if live else "would null"
            self.stdout.write(
                f"batch up to team {last_id}: {verb} {len(to_null['secret_api_token'])} token(s), "
                f"{len(to_null['secret_api_token_backup'])} backup(s)"
            )

        for team_id, column in uncovered:
            self.stdout.write(self.style.WARNING(f"skipped team {team_id} {column}: hash has no mirror or revocation"))

        verb = "Nulled" if live else "Would null"
        summary = (
            f"{verb} {nulled['secret_api_token']} token(s) and {nulled['secret_api_token_backup']} backup(s) "
            f"across {teams_seen} team(s); skipped {len(uncovered)} uncovered value(s)."
        )
        if not live:
            summary += " Dry run: nothing was written. Pass --live to write."
        self.stdout.write(self.style.WARNING(summary) if uncovered else self.style.SUCCESS(summary))
