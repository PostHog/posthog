"""Matches the metric names of one team with the bank, and asks the model which dashboards to suggest and to make."""

from __future__ import annotations

import json
import hashlib
import datetime as dt
from collections.abc import Sequence

from django.db import transaction
from django.utils import timezone

import structlog

from posthog.dataclasses import frozen
from posthog.models import Team

from products.dashboards.backend.facade.api import unknown_dashboard_ids
from products.metrics.backend.dashboard_import.catalog import CATALOG_LIMIT, MetricCatalog
from products.metrics.backend.models import (
    MetricsDashboardDiscovery,
    MetricsDashboardSuggestion,
    MetricsDashboardTemplate,
)
from products.metrics.backend.suggested_dashboards import prompts
from products.metrics.backend.suggested_dashboards.generation import GenerationRequest, generation_key
from products.metrics.backend.suggested_dashboards.llm import ModelFailed, ModelUnavailable, ask_model, text_block
from products.metrics.backend.suggested_dashboards.matching import TemplateMatch, match_template, metric_families
from products.metrics.backend.suggested_dashboards.spec import MAX_REASON_LENGTH, EvaluationAnswer, template_panels

logger = structlog.get_logger(__name__)

MAX_NEW_DASHBOARDS = 5
MIN_NEW_DASHBOARD_METRICS = 4
# A proposal that shares this much with a template that exists, or that waits for review, is not made again.
MAX_PROPOSAL_OVERLAP = 0.6
MAX_PROPOSAL_METRICS = 40


@frozen
class AnalysisResult:
    analyzed: bool
    suggestion_count: int = 0
    generation_requests: tuple[GenerationRequest, ...] = ()


def bank_revision() -> str:
    """Changes whenever a banked template is added, changed or withdrawn, so that every team gets analyzed again.

    It hashes what matching reads, not `updated_at`: a save that changes no panel, such as a review
    preview, must not start an analysis of every team.
    """
    approved = (
        MetricsDashboardTemplate.objects.filter(
            source=MetricsDashboardTemplate.Source.CURATED, status=MetricsDashboardTemplate.Status.APPROVED
        )
        .order_by("id")
        .values_list("id", "metric_names", "panels")
    )
    content = json.dumps([[str(template_id), names, panels] for template_id, names, panels in approved], sort_keys=True)
    return hashlib.sha256(content.encode()).hexdigest()[:16]


def _overlap(names: set[str], others: Sequence[str]) -> float:
    return len(names & set(others)) / len(names) if names else 0.0


def _proposals(answer: EvaluationAnswer, catalog: MetricCatalog, covered: set[str]) -> tuple[GenerationRequest, ...]:
    """The new dashboards of the answer that are worth a generation: real metric names, not covered, not made before."""
    existing = list(
        MetricsDashboardTemplate.objects.exclude(status=MetricsDashboardTemplate.Status.FAILED).values_list(
            "key", "metric_names"
        )
    )
    existing_keys = {key for key, _ in existing}
    requests: list[GenerationRequest] = []
    for proposal in answer.new_dashboards[:MAX_NEW_DASHBOARDS]:
        names = sorted(
            {
                entry.name
                for name in proposal.metric_names
                if (entry := catalog.resolve(name)) is not None and entry.name not in covered
            }
        )[:MAX_PROPOSAL_METRICS]
        if len(names) < MIN_NEW_DASHBOARD_METRICS:
            continue
        key = generation_key(names)
        name_set = set(names)
        if key in existing_keys or any(_overlap(name_set, others) >= MAX_PROPOSAL_OVERLAP for _, others in existing):
            continue
        requests.append(
            GenerationRequest(
                key=key,
                name=" ".join(proposal.name.split())[:200],
                description=" ".join(proposal.description.split())[:300],
                metric_names=tuple(names),
            )
        )
        existing.append((key, names))
        existing_keys.add(key)
    return tuple(requests)


def _save_suggestions(team: Team, suggested: dict[str, str], matches: dict[str, tuple[str, TemplateMatch]]) -> int:
    with transaction.atomic():
        current = {
            str(suggestion.template_id): suggestion
            for suggestion in MetricsDashboardSuggestion.objects.for_team(team.id).select_for_update()
        }
        keep: set[str] = set()
        for key, reason in suggested.items():
            template_id, match = matches[key]
            keep.add(template_id)
            values = {
                "matched_metric_names": list(match.matched_metric_names),
                "coverage": round(match.coverage, 3),
                "reason": " ".join(reason.split())[:MAX_REASON_LENGTH],
            }
            suggestion = current.get(template_id)
            if suggestion is None:
                MetricsDashboardSuggestion.objects.for_team(team.id).create(
                    team_id=team.id, template_id=template_id, **values
                )
                continue
            for field, value in values.items():
                setattr(suggestion, field, value)
            suggestion.save(update_fields=[*values, "updated_at"])
        # A suggestion that no longer fits goes away, unless the team still has its dashboard. A dismissed
        # suggestion stays too, because a later analysis that finds the same fit would suggest the template again.
        created = [suggestion.dashboard_id for suggestion in current.values() if suggestion.dashboard_id is not None]
        deleted = set(unknown_dashboard_ids(created, team_id=team.id)) if created else set()
        stale = [
            suggestion.id
            for template_id, suggestion in current.items()
            if template_id not in keep
            and suggestion.dismissed_at is None
            and (suggestion.dashboard_id is None or suggestion.dashboard_id in deleted)
        ]
        MetricsDashboardSuggestion.objects.for_team(team.id).filter(id__in=stale).delete()
    return len(suggested)


def _record_analysis(
    team: Team, names: list[str], revision: str, names_fingerprint: int | None, started_at: dt.datetime
) -> None:
    values: dict[str, object] = {
        "analyzed_metric_names": names,
        "bank_revision": revision,
        "analyzed_at": timezone.now(),
    }
    if names_fingerprint is not None:
        values["names_fingerprint"] = names_fingerprint
    MetricsDashboardDiscovery.objects.for_team(team.id).update_or_create(team_id=team.id, defaults=values)
    # This analysis read the changes noted before it started. A note written since then stays for the next one.
    MetricsDashboardDiscovery.objects.for_team(team.id).filter(noted_at__lte=started_at).update(noted_at=None)


def analyze_team(team_id: int, *, force: bool = False, names_fingerprint: int | None = None) -> AnalysisResult:
    """Update the suggestions of the team. Returns the new dashboards that the model wants generated.

    Without new metric names and without a change in the bank, nothing runs, unless `force` is set. Without AI
    consent or without a gateway, only the templates that most of the team's metrics fit are suggested.
    """
    team = Team.objects.select_related("organization").get(id=team_id)
    started_at = timezone.now()
    MetricsDashboardDiscovery.objects.for_team(team.id).update_or_create(
        team_id=team.id, defaults={"attempted_at": started_at}
    )
    catalog = MetricCatalog.load(team)
    entries = catalog.entries(limit=CATALOG_LIMIT)
    names = sorted(entry.name for entry in entries)
    revision = bank_revision()
    state = MetricsDashboardDiscovery.objects.for_team(team.id).first()
    new_names = set(names) - set(state.analyzed_metric_names if state else [])
    noted = state is not None and state.noted_at is not None
    if not force and state is not None and not noted and not new_names and state.bank_revision == revision:
        # Only names went away, so there is nothing to suggest. The analyzed names stay, so a name that
        # comes back is not new.
        if names_fingerprint is not None:
            MetricsDashboardDiscovery.objects.for_team(team.id).filter(id=state.id).update(
                names_fingerprint=names_fingerprint
            )
        return AnalysisResult(analyzed=False)
    if not names:
        _record_analysis(team, names, revision, names_fingerprint, started_at)
        return AnalysisResult(analyzed=True)

    # Only banked templates reach users. A generated template waits until someone banks it.
    templates = list(
        MetricsDashboardTemplate.objects.filter(
            source=MetricsDashboardTemplate.Source.CURATED, status=MetricsDashboardTemplate.Status.APPROVED
        )
    )
    # The catalog holds at most CATALOG_LIMIT names. Look up the template metrics so that a team with more
    # names still matches the templates it fits.
    catalog.look_up(team, {name for template in templates for name in template.metric_names})
    scored = [
        (template, match_template(template.key, template_panels(template.panels), catalog)) for template in templates
    ]
    candidates = [(template, match) for template, match in scored if match.is_candidate]
    matches = {template.key: (str(template.id), match) for template, match in candidates}

    answer: EvaluationAnswer | None = None
    if team.organization.is_ai_data_processing_approved:
        try:
            answer = ask_model(
                team_id=team.id,
                stage="evaluate",
                system=prompts.EVALUATION_SYSTEM,
                content=[text_block(prompts.evaluation_input(metric_families(entries), candidates))],
                answer_type=EvaluationAnswer,
            )
        except (ModelUnavailable, ModelFailed) as error:
            logger.warning("metrics_suggested_dashboards_evaluation_skipped", team_id=team.id, reason=str(error))

    if answer is not None:
        suggested = {item.key: item.reason for item in answer.suggested if item.key in matches}
    else:
        suggested = {template.key: "" for template, match in candidates if match.is_strong}
    count = _save_suggestions(team, suggested, matches)

    requests: tuple[GenerationRequest, ...] = ()
    if answer is not None:
        covered = {name for key in suggested for name in matches[key][1].matched_metric_names}
        requests = _proposals(answer, catalog, covered)
    _record_analysis(team, names, revision, names_fingerprint, started_at)
    return AnalysisResult(analyzed=True, suggestion_count=count, generation_requests=requests)
