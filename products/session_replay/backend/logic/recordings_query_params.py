import json

from pydantic import ValidationError
from rest_framework import exceptions

from posthog.schema import PropertyFilterType, RecordingsQuery

MAX_REPORTED_QUERY_ERRORS = 10
MAX_REPORTED_ERROR_TEXT = 100
# Pydantic quotes the rejected tag in these messages, so they get a fixed one instead.
TAG_ERROR_MESSAGES = {
    "union_tag_invalid": "Input tag does not match any of the expected tags",
    "union_tag_not_found": "Unable to extract the tag",
}


def recordings_query_has_event_filters(query: RecordingsQuery) -> bool:
    """Whether a query carries something the matching_events endpoint can highlight: an event filter,
    an action filter, or an event-property filter. The endpoint rejects queries without one, so both
    the endpoint's own precondition and any caller that decides whether to hit it share this check."""
    has_event_properties = any(
        getattr(prop, "type", None) == PropertyFilterType.EVENT for prop in (query.properties or [])
    )
    return bool(query.events) or bool(query.actions) or has_event_properties


def query_as_params_to_dict(params_dict: dict) -> dict:
    """
    before (if ever) we convert this to a query runner that takes a post
    we need to convert to a valid dict from the data that arrived in query params
    """
    converted = {}
    for key in params_dict:
        try:
            converted[key] = json.loads(params_dict[key]) if isinstance(params_dict[key], str) else params_dict[key]
        except json.JSONDecodeError:
            converted[key] = params_dict[key]

    # we used to accept this value,
    # but very unlikely to receive it now
    # it's safe to pop
    # to make sure any old URLs or filters don't error
    # if they still include it
    converted.pop("as_query", None)

    return converted


def filter_from_params_to_query(params: dict) -> RecordingsQuery:
    data_dict = query_as_params_to_dict(params)
    # we used to send `version` and it's not part of query, so we pop to make sure
    data_dict.pop("version", None)
    # we used to send `hogql_filtering` and it's not part of query, so we pop to make sure
    data_dict.pop("hogql_filtering", None)

    try:
        return RecordingsQuery.model_validate(data_dict)
    except ValidationError as pydantic_validation_error:
        raise exceptions.ValidationError(json.dumps(_reported_query_errors(pydantic_validation_error))) from None


def _reported_query_errors(error: ValidationError) -> list[dict[str, object]]:
    # Rejected values stay out of the response, so a large malformed param cannot inflate it.
    return [
        {
            "type": e["type"],
            "loc": [str(part)[:MAX_REPORTED_ERROR_TEXT] for part in e["loc"]],
            "msg": TAG_ERROR_MESSAGES.get(e["type"], e["msg"])[:MAX_REPORTED_ERROR_TEXT],
        }
        for e in error.errors(include_url=False, include_input=False, include_context=False)[:MAX_REPORTED_QUERY_ERRORS]
    ]
