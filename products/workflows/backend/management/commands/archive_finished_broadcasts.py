from django.core.management.base import BaseCommand, CommandError

from products.workflows.backend.services.finished_broadcasts import archive_finished_broadcasts


class Command(BaseCommand):
    help = (
        "Archive active broadcasts that finished sending, with the rule the automatic check uses. "
        "Ignores the feature flag. Prints what it would archive unless --apply is passed."
    )

    def add_arguments(self, parser):
        parser.add_argument("--team-id", type=int, action="append", dest="team_ids", help="Repeat for several teams.")
        parser.add_argument("--all-teams", action="store_true", help="Check the broadcasts of every team.")
        parser.add_argument("--apply", action="store_true", help="Archive. Without it, nothing is written.")

    def handle(self, *args, **options):
        team_ids = options["team_ids"]
        if bool(team_ids) == options["all_teams"]:
            raise CommandError("Pass exactly one of --team-id or --all-teams.")
        results = archive_finished_broadcasts(
            team_ids=None if options["all_teams"] else team_ids, apply=options["apply"]
        )
        mode = "Applied" if options["apply"] else "Dry run, nothing written"
        self.stdout.write(f"{mode}. Broadcasts by result:")
        for result, count in sorted(results.items()):
            label = result.value if options["apply"] or result != result.ARCHIVED else "would_archive"
            self.stdout.write(f"  {label}: {count}")
