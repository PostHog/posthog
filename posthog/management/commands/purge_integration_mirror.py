from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError, CommandParser

from posthog.integrations.mirror.purge import PurgePlan, plan_purge, purge_integration_mirror

# The command names at most this many teams in its output.
MAX_LISTED_TEAMS = 50


class Command(BaseCommand):
    help = (
        "Enqueue a Celery task that deletes the copies of one integration kind from the credentials service. "
        "This is the rollback of the dual write. Turn the kind off in the rollout flag first."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--kind", required=True, help="The integration kind to purge, for example slack.")
        parser.add_argument(
            "--team",
            dest="team_ids",
            type=int,
            action="append",
            help="Purge only this team. Repeat for more teams. Without it, the copies of every team are purged.",
        )
        parser.add_argument("--dry-run", action="store_true", help="Show what the purge selects. Enqueue nothing.")
        parser.add_argument(
            "--force",
            action="store_true",
            help="Purge also when the rollout flag still enables the kind for a selected team.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        kind: str = options["kind"].strip()
        if not kind:
            raise CommandError("--kind must not be empty")
        team_ids: list[int] | None = options["team_ids"]
        if team_ids is not None and any(team_id <= 0 for team_id in team_ids):
            raise CommandError("--team must be a positive team id")

        plan = plan_purge(kind, team_ids)
        self._report(plan)

        if options["dry_run"]:
            self.stdout.write("Dry run: enqueued nothing.")
            return
        if plan.blocked and not options["force"]:
            raise CommandError(
                f"Refusing to purge {kind}. Selected teams with the kind on in the rollout flag: "
                f"{len(plan.enabled_team_ids)}. Selected teams whose flag could not be evaluated: "
                f"{len(plan.unknown_team_ids)}. Turn the kind off in the flag first, or pass --force."
            )
        if not settings.CREDENTIALS_SERVICE_URL:
            self.stderr.write(
                "CREDENTIALS_SERVICE_URL is empty in this process. "
                "A worker with the same setting skips the purge and counts it as unconfigured."
            )
        task = purge_integration_mirror.delay(
            kind=kind, team_ids=None if plan.team_ids is None else list(plan.team_ids), force=options["force"]
        )
        self.stdout.write(f"Enqueued purge task {task.id}. Watch integrations_mirror_purge_runs_total for its result.")

    def _report(self, plan: PurgePlan) -> None:
        scope = "every team" if plan.team_ids is None else f"{len(plan.team_ids)} named teams"
        self.stdout.write(f"Kind: {plan.kind}. Purge scope: the copies of {scope}.")
        self.stdout.write(
            f"Django rows of the kind: {sum(plan.django_rows.values())} in {len(plan.django_rows)} teams. "
            "The service can also hold delete tombstones of teams with no Django rows."
        )
        self.stdout.write(f"Teams checked against the rollout flag: {len(plan.guarded_team_ids)}.")
        for team_id, count in sorted(plan.django_rows.items())[:MAX_LISTED_TEAMS]:
            self.stdout.write(f"  team {team_id}: {count} rows")
        if len(plan.django_rows) > MAX_LISTED_TEAMS:
            self.stdout.write(f"  ... and {len(plan.django_rows) - MAX_LISTED_TEAMS} more teams")
        if plan.enabled_team_ids:
            listed = ", ".join(str(team_id) for team_id in plan.enabled_team_ids[:MAX_LISTED_TEAMS])
            self.stdout.write(
                f"The rollout flag still enables the kind for {len(plan.enabled_team_ids)} teams: {listed}"
            )
        if plan.unknown_team_ids:
            listed = ", ".join(str(team_id) for team_id in plan.unknown_team_ids[:MAX_LISTED_TEAMS])
            self.stdout.write(
                f"The rollout flag could not be evaluated for {len(plan.unknown_team_ids)} teams: {listed}"
            )
        if not plan.blocked:
            self.stdout.write("The rollout flag is off for the kind in every checked team.")
