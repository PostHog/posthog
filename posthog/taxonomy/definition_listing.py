"""What the event and property definition list endpoints share.

Both endpoints list a hand-written query over a table that every tenant shares, so one slow list
can hold a database connection for as long as the caller waits. Bounding the statement sheds that
load at a point we choose and returns a 503 the caller can retry.
"""

from django.conf import settings
from django.db import router
from django.db.models import Field, Model

from rest_framework import status
from rest_framework.exceptions import APIException

from posthog.taxonomy.definition_metadata_view import DefinitionKind, metadata_select_columns

# The app database sets no statement_timeout, so without this a slow list keeps consuming database
# CPU until the gateway gives up at 120s, long after the client stopped waiting for it.
DEFINITION_LIST_STATEMENT_TIMEOUT_MS = 25_000


def definition_read_db_alias(model: type[Model], replica_opt_in: str | None = None) -> str:
    """The connection a list page reads from.

    The page fetch is an ORM RawQuerySet, so it follows the read router (see ReplicaRouter's
    opt-in list). The count query and the statement timeout have to land on that same connection
    or they describe a different session than the one doing the work. `replica_opt_in` is a name
    in READ_REPLICA_OPT_IN that sends this list to the replica without opting in every read of
    `model`. The lists pass the names of the ee models they read before the metadata tables
    replaced them, so the opt-in deployments already set keeps working.
    """
    if replica_opt_in in settings.READ_REPLICA_OPT_IN and "replica" in settings.DATABASES:
        return "replica"
    return router.db_for_read(model)


def definition_list_select(definition_model: type[Model], kind: DefinitionKind, metadata_table: str) -> list[str]:
    """The columns a definition list selects: the definition's own and its metadata, which a raw query sets as attributes.

    Sorted, so every caller emits the same statement text and pg_stat_statements keeps the query's load
    under one fingerprint.
    """
    definition_table = definition_model._meta.db_table
    # Qualified by table, so a column name both joined tables carry stays unambiguous.
    definition_columns = [
        f'{definition_table}."{field.column}"'
        for field in definition_model._meta.get_fields()
        if isinstance(field, Field) and field.column is not None
    ]
    return sorted([*definition_columns, *metadata_select_columns(kind, metadata_table)])


class DefinitionListTimedOut(APIException):
    # The taxonomic filter renders a failed list the same way as an empty one, so a generic 5xx
    # here reads to the user as an empty project. A stable code lets the client tell a timed-out
    # list apart from any other server error and offer a retry instead. Each endpoint subclasses
    # this to name its own code and message.
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
