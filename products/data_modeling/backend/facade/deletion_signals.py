from collections.abc import Callable

from django.dispatch import Signal

saved_query_deleted = Signal()


def connect_saved_query_deleted(receiver: Callable[..., None], *, dispatch_uid: str) -> None:
    """``receiver`` gets ``team_id=`` and ``table_names=``, the names a join or proposal can store for the deleted view."""
    saved_query_deleted.connect(receiver, dispatch_uid=dispatch_uid)
