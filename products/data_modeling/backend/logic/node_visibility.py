from typing import TYPE_CHECKING

from django.db.models import Q, QuerySet

from products.data_modeling.backend.facade.enums import NodeType
from products.data_modeling.backend.logic.flags import is_managed_viewset_enabled
from products.data_modeling.backend.logic.saved_query_reads import allowed_saved_query_ids
from products.warehouse_sources.backend.facade.api import denied_table_ids

if TYPE_CHECKING:
    from posthog.models.team import Team

    from products.access_control.backend.facade.user_access_control import UserAccessControl


def metric_nodes_hidden(user_access_control: "UserAccessControl") -> bool:
    return not user_access_control.check_access_level_for_resource("data_catalog", required_level="viewer")


def managed_views_hidden(team: "Team") -> bool:
    return not is_managed_viewset_enabled(team)


def exclude_hidden_nodes(queryset: QuerySet, team: "Team", user_access_control: "UserAccessControl") -> QuerySet:
    queryset = queryset.exclude(saved_query__deleted=True)
    if managed_views_hidden(team):
        queryset = queryset.exclude(saved_query__managed_viewset__isnull=False)
    if metric_nodes_hidden(user_access_control):
        return queryset.exclude(type=NodeType.METRIC)
    return queryset


def unreadable_nodes(team_id: int, user_access_control: "UserAccessControl") -> Q:
    """Nodes whose view or warehouse table this caller may not read."""
    readable_views = allowed_saved_query_ids(team_id, user_access_control)
    denied_tables = [str(table_id) for table_id in denied_table_ids(team_id, user_access_control)]
    return (Q(saved_query_id__isnull=False) & ~Q(saved_query_id__in=readable_views)) | Q(
        saved_query_id__isnull=True, properties__warehouse_table_id__in=denied_tables
    )
