"""The scanner list filterset, its ordering, and the query keys that count as user-chosen filters."""

from django.db.models import CharField, F, IntegerField, OuterRef, Q, QuerySet, Subquery, Sum, Value
from django.db.models.functions import Coalesce, NullIf

import django_filters
from rest_framework.exceptions import ValidationError

from posthog.models.integer_field_bounds import BIG_INTEGER_FIELD_MAX
from posthog.models.tag import tagify

from products.replay_vision.backend.api.filters import MultiChoiceFilter, OrderByFilter, split_csv, validate_csv_choices
from products.replay_vision.backend.models.replay_scanner import ReplayScanner, ScannerType
from products.replay_vision.backend.quota import current_period_bounds, scanner_period_receipts
from products.replay_vision.backend.scanner_access import is_experiment_accessible, scanner_experiment_scope_q
from products.replay_vision.backend.scope.experiment import ExperimentScope

# Query keys that narrow which sessions a scanner matches. Date keys are schedule-controlled
# and stripped on save, so they never count as user-chosen filters.
SCANNER_QUERY_FILTER_KEYS = (
    "events",
    "actions",
    "properties",
    "console_log_filters",
    "having_predicates",
    "duration",
    "distinct_ids",
)

SCANNER_ORDER_FIELDS = (
    "name",
    "created_at",
    "updated_at",
    "scanner_type",
    "enabled",
    "sampling_rate",
    "created_by",
    "credits_this_month",
)

_SCANNER_ENABLED_CHOICES = frozenset({"enabled", "disabled"})

# Map `?enabled=true/false/1/0` to the CSV form so the conventional boolean stays supported.
_SCANNER_ENABLED_ALIASES = {"true": "enabled", "false": "disabled", "1": "enabled", "0": "disabled"}


class _ScannerOrderByFilter(OrderByFilter):
    """Plain columns + `created_by` sorted by the display label so UI order matches the column."""

    _allowed_keys = frozenset(SCANNER_ORDER_FIELDS)

    def _handle(self, qs: QuerySet[ReplayScanner], key: str, descending: bool) -> QuerySet[ReplayScanner]:
        if key == "credits_this_month":
            # Same receipts and window as `credits_this_month`, in SQL so the database can order by it.
            organization_id = qs.values_list("team__organization_id", flat=True).first()
            if organization_id is None:
                return qs.order_by(self._tiebreaker)
            period = current_period_bounds(organization_id)
            spend = (
                scanner_period_receipts(organization_id, period)
                .filter(scanner_id=OuterRef("pk"))
                .order_by()
                .values("scanner_id")
                .annotate(total=Sum("credits"))
                .values("total")
            )
            qs = qs.annotate(
                _order_credits=Coalesce(Subquery(spend, output_field=IntegerField()), Value(0)),
            )
            return self._order_plain(qs, "_order_credits", descending)
        if key == "created_by":
            # Mirrors the frontend `createdByLabel` fallback so a row rendered "Brown" sorts on "Brown", not its email.
            qs = qs.annotate(
                _order_created_by=Coalesce(
                    NullIf(F("created_by__first_name"), Value("")),
                    NullIf(F("created_by__last_name"), Value("")),
                    F("created_by__email"),
                    output_field=CharField(),
                ),
            )
            return self._order_nulls_last(qs, "_order_created_by", descending)
        return self._order_plain(qs, key, descending)


class ReplayScannerFilter(django_filters.FilterSet):
    enabled = django_filters.CharFilter(
        method="_filter_enabled",
        help_text=(
            "Filter by enabled state. Accepts `enabled`, `disabled`, a comma-separated list of both, "
            "or the boolean form `true`/`false`. Omit to list every scanner."
        ),
    )
    scanner_type = MultiChoiceFilter(
        field_name="scanner_type",
        valid_choices=frozenset(v for v, _ in ScannerType.choices),
        help_text=("Filter by scanner type (monitor, classifier, scorer, summarizer). Accepts a comma-separated list."),
    )
    emits_signals = django_filters.BooleanFilter(
        field_name="emits_signals",
        help_text="Filter to scanners that emit Signals.",
    )
    created_by = django_filters.CharFilter(
        method="_filter_created_by",
        help_text="Filter to scanners created by the given user IDs (comma-separated).",
    )
    search = django_filters.CharFilter(
        method="_filter_search",
        help_text="Case-insensitive substring match across name, description, and the prompt in scanner_config.",
    )
    experiment_id = django_filters.CharFilter(
        method="_filter_experiment_id",
        help_text="Filter to scanners whose scope watches the given experiment.",
    )
    scope_kind = django_filters.ChoiceFilter(
        method="_filter_scope_kind",
        choices=[(ExperimentScope.kind, "Experiment")],
        help_text="Filter to scanners whose scope is of this kind.",
    )
    tags = django_filters.CharFilter(
        method="_filter_tags",
        help_text="Filter to scanners carrying at least one of the given tags (comma-separated).",
    )
    order_by = _ScannerOrderByFilter(
        help_text=f"Sort scanners by {', '.join(SCANNER_ORDER_FIELDS)}. Prefix with `-` for descending.",
    )

    class Meta:
        model = ReplayScanner
        fields = ["enabled", "scanner_type", "emits_signals", "created_by", "search", "experiment_id", "tags"]

    @staticmethod
    def _filter_enabled(queryset: QuerySet[ReplayScanner], _name: str, value: str) -> QuerySet[ReplayScanner]:
        # `method=` bypasses `MultiChoiceFilter.filter`, so call the shared validator directly.
        normalized = ",".join(_SCANNER_ENABLED_ALIASES.get(v.strip().lower(), v) for v in split_csv(value))
        values = set(validate_csv_choices(normalized, _SCANNER_ENABLED_CHOICES, "enabled"))
        if not values or values == _SCANNER_ENABLED_CHOICES:
            return queryset
        return queryset.filter(enabled=("enabled" in values))

    @staticmethod
    def _filter_created_by(queryset: QuerySet[ReplayScanner], _name: str, value: str) -> QuerySet[ReplayScanner]:
        tokens = split_csv(value)
        if not tokens:
            return queryset
        invalid = sorted(t for t in tokens if not t.isdecimal())
        if invalid:
            raise ValidationError({"created_by": f"Non-numeric value(s) {invalid}; user IDs must be integers."})
        return queryset.filter(created_by_id__in=[int(t) for t in tokens])

    def _filter_experiment_id(
        self, queryset: QuerySet[ReplayScanner], _name: str, value: str
    ) -> QuerySet[ReplayScanner]:
        # An int, not NumberFilter's Decimal, which the JSONField lookup can't serialize to JSON.
        # isdecimal, not isdigit: isdigit accepts characters like superscripts that int() rejects.
        # Cap at the Postgres bigint max the id column can hold: a larger value can't be a real PK,
        # and feeding it to the id lookup below raises NumericValueOutOfRange (a 500) instead of a 400.
        stripped = value.strip()
        if not stripped.isdecimal() or not 1 <= int(stripped) <= BIG_INTEGER_FIELD_MAX:
            raise ValidationError({"experiment_id": "Must be a positive integer."})
        experiment_id = int(stripped)
        # Gate on the caller's experiment access, mirroring validate_experiment_targeting and
        # _can_view_targeted_experiment: without it, a scanner-viewer could pass ?experiment_id= to
        # confirm (by match count and returned scanner names) that a scanner targets an experiment
        # they can't otherwise see. An inaccessible or nonexistent id reads as no matches.
        # Reuse the viewset's resolved team and access control rather than reparsing the URL:
        # view.team_id handles @current and token-derived teams, and user_access_control is already built.
        view = self.request.parser_context.get("view") if self.request else None
        if view is None or not is_experiment_accessible(view.user_access_control, view.team_id, experiment_id):
            return queryset.none()
        return queryset.filter(scanner_experiment_scope_q(experiment_ids=[experiment_id]))

    @staticmethod
    def _filter_scope_kind(queryset: QuerySet[ReplayScanner], _name: str, value: str) -> QuerySet[ReplayScanner]:
        if not value:
            return queryset
        # Only the column answers this: neither older store records a kind, because both only ever
        # meant "experiment". A row still held in one of them is reachable through ?experiment_id=.
        return queryset.filter(scope__kind=value)

    @staticmethod
    def _filter_search(queryset: QuerySet[ReplayScanner], _name: str, value: str) -> QuerySet[ReplayScanner]:
        q = value.strip()
        if not q:
            return queryset
        return queryset.filter(
            Q(name__icontains=q) | Q(description__icontains=q) | Q(scanner_config__prompt__icontains=q)
        )

    @staticmethod
    def _filter_tags(queryset: QuerySet[ReplayScanner], _name: str, value: str) -> QuerySet[ReplayScanner]:
        # Writes normalize tag names through tagify(), so filter values must be normalized the same way.
        tags = [tagify(tag) for tag in split_csv(value)]
        if not tags:
            return queryset
        # distinct(): a scanner matching several requested tags would otherwise appear once per match.
        return queryset.filter(tagged_items__tag__name__in=tags).distinct()
