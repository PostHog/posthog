"""Signal emitter for sentry `issues` (record kind: issue).

`first_seen` and `last_seen` are ISO strings; `culprit` names the failing code path.
`project` is a JSON object, and Sentry sends `count` as a string.
"""

from products.signals.backend.emission._common import make_flat_emitter
from products.signals.backend.emission._prompts import ERROR_ACTIONABILITY_PROMPT, ERROR_SUMMARIZATION_PROMPT
from products.signals.backend.emission.fetchers.data_warehouse import data_warehouse_record_fetcher
from products.signals.backend.emission.registry import PreviewRecordDisplay, SignalSourceTableConfig

SENTRY_FIELDS = (
    "id",
    "title",
    "culprit",
    "level",
    "status",
    "permalink",
    "short_id",
    "first_seen",
    "last_seen",
    "JSONExtractString(project, 'slug') AS project_slug",
    "JSONExtractString(project, 'name') AS project_name",
    "count AS event_count",
    "user_count",
)

SENTRY_CONFIG = SignalSourceTableConfig(
    source_product="sentry",
    source_type="issue",
    emitter=make_flat_emitter(
        source_product="sentry",
        source_type="issue",
        id_field="id",
        title_field="title",
        body_field="culprit",
        extra_fields=(
            "level",
            "status",
            "permalink",
            "short_id",
            "first_seen",
            "last_seen",
            "project_slug",
            "project_name",
            "event_count",
            "user_count",
        ),
    ),
    record_fetcher=data_warehouse_record_fetcher,
    partition_field="first_seen",
    partition_field_is_datetime_string=True,
    fields=SENTRY_FIELDS,
    where_clause="status NOT IN ('resolved', 'ignored')",
    emittable_where="title IS NOT NULL AND title != ''",
    preview_record=PreviewRecordDisplay(id="id", identifier="short_id", title="title", url="permalink"),
    max_records=500,
    cursor_id_field="id",
    first_sync_lookback_days=1,
    actionability_prompt=ERROR_ACTIONABILITY_PROMPT,
    summarization_prompt=ERROR_SUMMARIZATION_PROMPT,
    description_summarization_threshold_chars=2000,
)
