"""The curated part of the bank: one JSON file for each well-known source of metrics, such as Envoy or Redis.

A sweep copies the files into the template table, so that curated and generated templates share one table
and one review flow. A file needs no review: it is approved when it lands.
"""

from __future__ import annotations

import json
import hashlib
from functools import cache
from pathlib import Path

from django.db import transaction

from posthog.dataclasses import frozen

from products.dashboards.backend.facade.api import unknown_dashboard_ids
from products.metrics.backend.models import MetricsDashboardSuggestion, MetricsDashboardTemplate
from products.metrics.backend.suggested_dashboards.dashboards import drop_preview
from products.metrics.backend.suggested_dashboards.matching import template_metric_names
from products.metrics.backend.suggested_dashboards.spec import TemplateDefinition

BANK_DIR = Path(__file__).parent / "bank"


@frozen
class CuratedTemplate:
    key: str
    definition: TemplateDefinition
    content_hash: str


@cache
def curated_templates() -> tuple[CuratedTemplate, ...]:
    templates = []
    for path in sorted(BANK_DIR.glob("*.json")):
        raw = path.read_text()
        templates.append(
            CuratedTemplate(
                key=path.stem,
                definition=TemplateDefinition.model_validate(json.loads(raw)),
                content_hash=hashlib.sha256(raw.encode()).hexdigest(),
            )
        )
    return tuple(templates)


def _lock_suggestions_to_merge(curated: dict[str, CuratedTemplate]) -> bool:
    """Lock the suggestions that a merge moves. Returns False when no replaced template has any.

    An analysis locks suggestions before it inserts one, which needs the template row. Taking the
    suggestion locks before the template locks keeps the same order, so the two cannot deadlock.
    """
    merging = [key for key, template in curated.items() if template.definition.replaces]
    sources = MetricsDashboardTemplate.objects.filter(
        source=MetricsDashboardTemplate.Source.GENERATED,
        key__in=[name for key in merging for name in curated[key].definition.replaces],
    ).values_list("id", flat=True)
    if not MetricsDashboardSuggestion.objects.unscoped().filter(template_id__in=sources).exists():
        return False
    targets = MetricsDashboardTemplate.objects.filter(
        source=MetricsDashboardTemplate.Source.CURATED, key__in=merging
    ).values_list("id", flat=True)
    list(
        MetricsDashboardSuggestion.objects.unscoped()
        .select_for_update(of=("self",))
        .filter(template_id__in=[*sources, *targets])
        .order_by("id")
        .values_list("id", flat=True)
    )
    return True


def _merge_suggestions(source: MetricsDashboardTemplate, target: MetricsDashboardTemplate) -> int:
    """Move the suggestions of `source` to `target`, so that a dismissal or a created dashboard stays."""
    moving = list(MetricsDashboardSuggestion.objects.unscoped().filter(template=source))
    if not moving:
        return 0
    kept = {
        suggestion.team_id: suggestion
        for suggestion in MetricsDashboardSuggestion.objects.unscoped().filter(
            template=target, team_id__in=[suggestion.team_id for suggestion in moving]
        )
    }
    for suggestion in moving:
        current = kept.get(suggestion.team_id)
        if current is None:
            suggestion.template = target
            suggestion.save(update_fields=["template", "updated_at"])
            kept[suggestion.team_id] = suggestion
            continue
        current.dismissed_at = current.dismissed_at or suggestion.dismissed_at
        linked = [linked_id for linked_id in (current.dashboard_id, suggestion.dashboard_id) if linked_id is not None]
        deleted = set(unknown_dashboard_ids(linked, team_id=current.team_id)) if linked else set()
        # Keep a live dashboard over a deleted one, and the target's when both are live.
        current.dashboard_id = next(
            (linked_id for linked_id in linked if linked_id not in deleted), current.dashboard_id
        )
        current.save(update_fields=["dismissed_at", "dashboard_id", "updated_at"])
        suggestion.delete()
    return len(moving)


def sync_curated_templates() -> int:
    """Bring the template table in line with the bank files. Returns how many rows changed."""
    curated = {template.key: template for template in curated_templates()}
    changed = 0
    with transaction.atomic():
        merging = _lock_suggestions_to_merge(curated)
        existing = {
            row.key: row
            for row in MetricsDashboardTemplate.objects.select_for_update().filter(
                source=MetricsDashboardTemplate.Source.CURATED
            )
        }
        for key, template in curated.items():
            definition = template.definition
            replaced = {
                row.key: row
                # A generating row waits for a later sweep, so a late generation step cannot write onto the banked row.
                for row in MetricsDashboardTemplate.objects.select_for_update()
                .filter(source=MetricsDashboardTemplate.Source.GENERATED, key__in=definition.replaces)
                .exclude(status=MetricsDashboardTemplate.Status.GENERATING)
            }
            # The first replaced template becomes the file's row, so it keeps its id and its suggestions.
            row = existing.get(key) or next(
                (replaced.pop(name) for name in definition.replaces if name in replaced), None
            )
            if (
                row is None
                or row.source != MetricsDashboardTemplate.Source.CURATED
                or row.content_hash != template.content_hash
                or row.status != MetricsDashboardTemplate.Status.APPROVED
            ):
                values: dict[str, object] = {
                    "key": key,
                    "name": definition.name,
                    "description": definition.description,
                    "source": MetricsDashboardTemplate.Source.CURATED,
                    "status": MetricsDashboardTemplate.Status.APPROVED,
                    "panels": [panel.model_dump(mode="json") for panel in definition.panels],
                    "variables": definition.variables,
                    "metric_names": template_metric_names(definition.panels),
                    "content_hash": template.content_hash,
                    "source_team_id": None,
                    "generation": {},
                    "reviewed_by": None,
                    "reviewed_at": None,
                }
                if row is None:
                    row = MetricsDashboardTemplate.objects.create(**values)
                else:
                    drop_preview(row)
                    for field, value in values.items():
                        setattr(row, field, value)
                    row.save()
                changed += 1
            for old in replaced.values():
                moved = _merge_suggestions(old, row) if merging else 0
                if moved or old.status != MetricsDashboardTemplate.Status.REJECTED:
                    old.status = MetricsDashboardTemplate.Status.REJECTED
                    old.save(update_fields=["status", "updated_at"])
                    changed += 1
        # A file that left the bank stops being suggested, but its row stays for the suggestions that point at it.
        changed += (
            MetricsDashboardTemplate.objects.filter(source=MetricsDashboardTemplate.Source.CURATED)
            .exclude(key__in=list(curated))
            .exclude(status=MetricsDashboardTemplate.Status.REJECTED)
            .update(status=MetricsDashboardTemplate.Status.REJECTED)
        )
    return changed
