from collections.abc import Collection

from posthog.clickhouse.traces.stored_traces import find_stored_trace_ids
from posthog.models import Team, User

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType


def load_stored_trace_ids(team: Team, user: User | None, trace_ids: Collection[str]) -> frozenset[str]:
    if not trace_ids:
        return frozenset()
    # Tracing has its own access control, apart from the llm_analytics access that opens the trace.
    if user is not None and not authorization.check(
        resource=Resource(type=ResourceType.TRACING, project_id=team.pk),
        action=Action.VIEW,
        subject=Subject(user_id=user.pk),
    ):
        return frozenset()
    return find_stored_trace_ids(team, trace_ids)
