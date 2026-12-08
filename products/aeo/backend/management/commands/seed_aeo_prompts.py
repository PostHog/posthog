import dataclasses
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from posthog.models.team import Team
from posthog.security.llm_prompt_sanitization import sanitize_user_text

from products.aeo.backend import catalog, jev
from products.aeo.backend.facade.contracts import PROMPT_TOPIC_MAX_LENGTH, PromptLimitError
from products.aeo.backend.models import AEOPrompt
from products.aeo.backend.seeding import PromptCandidate, import_prompts_csv, upsert_prompts
from products.ml_inference.backend.facade.contracts import MAX_OPTIONS_PER_QUESTION, DecisionQuestion
from products.ml_inference.backend.facade.enums import DecisionQuestionType

# Below this the model is guessing between topics, and an empty topic is better than a wrong one.
KEEP_TOPIC_CONFIDENCE = 0.4


class Command(BaseCommand):
    help = "Seed the AEO citation prompt set from a CSV — a hand-written control set or an external export."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--team-id", type=int, required=True)
        parser.add_argument("--csv", type=str, required=True, help="CSV of prompts to import.")
        parser.add_argument(
            "--csv-source",
            choices=[AEOPrompt.Source.IMPORTED, AEOPrompt.Source.MANUAL],
            default=AEOPrompt.Source.IMPORTED,
            help="Source label for CSV rows: 'manual' for the hand-written control set.",
        )
        parser.add_argument("--dry-run", action="store_true", help="Print candidates without saving.")

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            team = Team.objects.get(id=options["team_id"])
        except Team.DoesNotExist:
            raise CommandError(f"Team {options['team_id']} does not exist")

        candidates = import_prompts_csv(options["csv"], source=options["csv_source"])
        if jev.mode(team.id) == "live":
            candidates = _with_topics(team.id, candidates)
        for candidate in candidates:
            self.stdout.write(f"  [{candidate.source}] {candidate.text[:100]}")

        if options["dry_run"]:
            self.stdout.write(self.style.SUCCESS(f"Dry run: {len(candidates)} candidates, nothing saved"))
            return

        try:
            result = upsert_prompts(team, candidates)
        except PromptLimitError as error:
            raise CommandError(str(error)) from error
        if result["skipped"]:
            self.stdout.write(self.style.WARNING(f"Skipped {result['skipped']} empty or oversized prompt(s)"))
        total_active = AEOPrompt.objects.for_team(team.id).filter(active=True).count()
        self.stdout.write(
            self.style.SUCCESS(
                f"Seeded {result['created']} new / {result['updated']} updated prompts "
                f"({total_active} active total for team {team.id})"
            )
        )


def _with_topics(team_id: int, candidates: list[PromptCandidate]) -> list[PromptCandidate]:
    """Give each untagged prompt the closest topic the team already tracks, when Jev is confident of one."""
    untagged = [index for index, candidate in enumerate(candidates) if not candidate.topic]
    live_prompts = AEOPrompt.objects.for_team(team_id).filter(archived_at__isnull=True).exclude(topic="")
    stored = list(dict.fromkeys(live_prompts.values_list("topic", flat=True)))[:MAX_OPTIONS_PER_QUESTION]
    # An imported CSV can be an external export, so the text the model reads is cleaned the way the keyword path
    # cleans it. A pick maps back to the stored topic, so tagged prompts group with the ones already there.
    topics = {cleaned: topic for topic in stored if (cleaned := sanitize_user_text(topic, PROMPT_TOPIC_MAX_LENGTH))}
    if not untagged or not topics:
        return candidates
    own = catalog.own_domains(team_id)
    question = DecisionQuestion(
        type=DecisionQuestionType.CHOICE,
        instructions="Which topic does the tracked question `{key}` belong to?",
        criteria={topic: topic for topic in topics},
    )
    answers = jev.with_fallback(
        lambda: jev.ask(
            team_id,
            question,
            feature="topic_tagging",
            context={"site": sanitize_user_text(own[0], 200) if own else "unknown"},
            items=[sanitize_user_text(candidates[index].text, jev.STATE_TEXT_CHARS) for index in untagged],
            item_key="questions",
        ),
        lambda: [],
        team_id=team_id,
        feature="topic_tagging",
    )
    tagged = list(candidates)
    for index, answer in zip(untagged, answers):
        # Only a topic the team already tracks: the model's choice is not checked against the options.
        if (topic := jev.choice(answer, min_confidence=KEEP_TOPIC_CONFIDENCE)) in topics:
            tagged[index] = dataclasses.replace(tagged[index], topic=topics[topic])
    return tagged
