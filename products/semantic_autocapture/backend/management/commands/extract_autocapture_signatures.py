import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from django.core.management.base import BaseCommand, CommandParser

from products.semantic_autocapture.backend.facade import api
from products.semantic_autocapture.backend.facade.contracts import SignatureExtractionInput


class Command(BaseCommand):
    help = "Dump the most clicked autocapture element signatures of a team as JSON, for review by hand"

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--team-id", type=int, required=True)
        parser.add_argument("--days", type=int, default=7)
        parser.add_argument("--min-clicks", type=int, default=10)
        parser.add_argument("--limit", type=int, default=500)
        parser.add_argument("--output", type=Path, default=None, help="File to write. Prints to stdout when omitted.")
        parser.add_argument(
            "--interpret",
            action="store_true",
            help="Also ask the model for each signature's intent and candidate event name (one gateway call per 25).",
        )
        parser.add_argument(
            "--cluster",
            action="store_true",
            help="Also embed the interpretations and group them; implies --interpret and adds a cluster id per row.",
        )
        parser.add_argument(
            "--label",
            action="store_true",
            help="Also name each cluster as one event with a justified member list; implies --cluster.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        now = datetime.now(UTC)
        signatures = api.extract_signatures(
            SignatureExtractionInput(
                team_id=options["team_id"],
                date_from=now - timedelta(days=options["days"]),
                date_to=now,
                min_clicks=options["min_clicks"],
                limit=options["limit"],
            )
        )
        rows = [{**asdict(signature), "sentence": api.render_signature(signature)} for signature in signatures]
        events: list[dict[str, Any]] = []
        if options["interpret"] or options["cluster"] or options["label"]:
            interpretations = api.interpret_signatures(options["team_id"], signatures)
            for row, interpretation in zip(rows, interpretations):
                row.update(
                    intent=interpretation.intent, event_name=interpretation.event_name, nameable=interpretation.nameable
                )
            if options["cluster"] or options["label"]:
                clusters = api.cluster_signatures(options["team_id"], signatures, interpretations)
                for cluster_id, cluster in enumerate(clusters):
                    for index in cluster.members:
                        rows[index]["cluster"] = cluster_id
                if options["label"]:
                    labels = api.label_clusters(options["team_id"], clusters, signatures, interpretations)
                    events = [asdict(label) for label in labels]
        payload = json.dumps({"signatures": rows, "events": events}, default=str, indent=2)
        if options["output"] is None:
            self.stdout.write(payload)
            return
        options["output"].write_text(payload)
        self.stdout.write(f"Wrote {len(signatures)} signatures to {options['output']}")
