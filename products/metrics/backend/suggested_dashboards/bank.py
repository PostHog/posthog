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

from products.metrics.backend.models import MetricsDashboardSuggestion, MetricsDashboardTemplate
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


def _merge_suggestions(source: MetricsDashboardTemplate, target: MetricsDashboardTemplate) -> int:
    """Move the suggestions of `source` to `target`, so that a dismissal or a created dashboard stays."""
    moved = 0
    kept = {
        suggestion.team_id: suggestion
        for suggestion in MetricsDashboardSuggestion.objects.unscoped().select_for_update().filter(template=target)
    }
    for suggestion in MetricsDashboardSuggestion.objects.unscoped().select_for_update().filter(template=source):
        moved += 1
        current = kept.get(suggestion.team_id)
        if current is None:
            suggestion.template = target
            suggestion.save(update_fields=["template", "updated_at"])
            kept[suggestion.team_id] = suggestion
            continue
        current.dismissed_at = current.dismissed_at or suggestion.dismissed_at
        current.dashboard_id = current.dashboard_id or suggestion.dashboard_id
        current.save(update_fields=["dismissed_at", "dashboard_id", "updated_at"])
        suggestion.delete()
    return moved


def sync_curated_templates() -> int:
    """Bring the template table in line with the bank files. Returns how many rows changed."""
    curated = {template.key: template for template in curated_templates()}
    changed = 0
    with transaction.atomic():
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
                for row in MetricsDashboardTemplate.objects.select_for_update().filter(
                    source=MetricsDashboardTemplate.Source.GENERATED, key__in=definition.replaces
                )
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
                values = {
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
                }
                if row is None:
                    row = MetricsDashboardTemplate.objects.create(**values)
                else:
                    for field, value in values.items():
                        setattr(row, field, value)
                    row.save()
                changed += 1
            for old in replaced.values():
                moved = _merge_suggestions(old, row)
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
