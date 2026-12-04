from dataclasses import dataclass, field
from typing import Any, Optional

from products.warehouse_sources.sources.sdk import (
    DependentEndpointConfig,
    IncrementalField,
    IncrementalFieldType,
    incremental_field,
)

# Maximum the entity list endpoints accept; anything higher is rejected with "per-page parameter
# must be between 1 and 200".
PAGE_SIZE = 200


@dataclass(frozen=True)
class OpenAlexEndpointConfig:
    name: str
    # Path segment of the entity list endpoint, e.g. `/works`.
    path: str
    # Every OpenAlex entity is keyed by its canonical OpenAlex URL, e.g.
    # `https://openalex.org/W3038568908`. Unique across the whole entity type.
    primary_keys: tuple[str, ...] = ("id",)
    # Date OpenAlex first indexed the record. Stable (unlike `updated_date`, which moves on
    # every metadata revision), so it is safe to partition on.
    partition_key: Optional[str] = "created_date"
    # Name of the source config field holding an optional OpenAlex filter expression that
    # scopes this table. Only set for the entity types too large to sync in full.
    filter_config_field: Optional[str] = None
    # Value passed as `sort=`. Only `works` has a free, time-ordered sort, and it is the only
    # endpoint whose response order we can guarantee.
    sort: Optional[str] = None
    # Rows carry large nested structures (abstracts, reference lists), so batch them tighter
    # than the pipeline default to keep the source-to-Arrow conversion off the memory ceiling.
    large_rows: bool = False
    page_size: int = PAGE_SIZE
    # Set for endpoints nested under a parent resource (e.g. /collections/{id}/members).
    fanout: Optional[DependentEndpointConfig] = None
    # Read by the shared fan-out helper. No fan-out endpoint has a server-side time filter.
    incremental_fields: list[Any] = field(default_factory=list)
    default_incremental_field: Optional[str] = None
    # OpenAlex serves these routes only to a personal API key, and they can hold the key owner's
    # private lists, so the table is off by default and its access is checked per table.
    needs_personal_key: bool = False


OPENALEX_ENDPOINTS: dict[str, OpenAlexEndpointConfig] = {
    "works": OpenAlexEndpointConfig(
        name="works",
        path="/works",
        filter_config_field="works_filter",
        sort="publication_date",
        large_rows=True,
    ),
    "authors": OpenAlexEndpointConfig(
        name="authors",
        path="/authors",
        filter_config_field="authors_filter",
    ),
    "awards": OpenAlexEndpointConfig(
        name="awards",
        path="/awards",
        filter_config_field="awards_filter",
    ),
    "sources": OpenAlexEndpointConfig(name="sources", path="/sources"),
    "institutions": OpenAlexEndpointConfig(name="institutions", path="/institutions"),
    "publishers": OpenAlexEndpointConfig(name="publishers", path="/publishers"),
    "funders": OpenAlexEndpointConfig(name="funders", path="/funders"),
    "topics": OpenAlexEndpointConfig(name="topics", path="/topics"),
    "keywords": OpenAlexEndpointConfig(name="keywords", path="/keywords"),
    "domains": OpenAlexEndpointConfig(name="domains", path="/domains"),
    "fields": OpenAlexEndpointConfig(name="fields", path="/fields"),
    "subfields": OpenAlexEndpointConfig(name="subfields", path="/subfields"),
    "sdgs": OpenAlexEndpointConfig(name="sdgs", path="/sdgs"),
    "study_designs": OpenAlexEndpointConfig(name="study_designs", path="/study-designs"),
    "countries": OpenAlexEndpointConfig(name="countries", path="/countries"),
    "continents": OpenAlexEndpointConfig(name="continents", path="/continents"),
    "languages": OpenAlexEndpointConfig(name="languages", path="/languages"),
    "work_types": OpenAlexEndpointConfig(name="work_types", path="/work-types"),
    "source_types": OpenAlexEndpointConfig(name="source_types", path="/source-types"),
    "institution_types": OpenAlexEndpointConfig(name="institution_types", path="/institution-types"),
    "licenses": OpenAlexEndpointConfig(name="licenses", path="/licenses"),
    "indexes": OpenAlexEndpointConfig(name="indexes", path="/indexes"),
    "source_lists": OpenAlexEndpointConfig(name="source_lists", path="/source-lists"),
    # One row per harvested copy of a work. The `id` is a namespaced harvest identifier such as
    # `doi:10.7717/peerj.4375` rather than an OpenAlex URL, but it is still unique per copy.
    # Rows carry no `created_date`, and `ingested_at` is null on many older copies, so there is
    # no stable date to partition on.
    "locations": OpenAlexEndpointConfig(
        name="locations",
        path="/locations",
        partition_key=None,
        filter_config_field="locations_filter",
    ),
    # The public collections OpenAlex keeps (country groups and the like), plus the key owner's own.
    # The list takes no date filter, so it is a full refresh.
    "collections": OpenAlexEndpointConfig(
        name="collections",
        path="/collections",
        # The collections list caps `per_page` at 100.
        page_size=100,
        needs_personal_key=True,
    ),
    # Member rows carry only the member `id` and `added_at`. A member id is unique only inside
    # its collection, so the key includes the collection.
    "collection_members": OpenAlexEndpointConfig(
        name="collection_members",
        path="/collections/{collection_id}/members",
        primary_keys=("collection_id", "id"),
        partition_key="added_at",
        page_size=1000,
        needs_personal_key=True,
        fanout=DependentEndpointConfig(
            parent_name="collections",
            resolve_param="collection_id",
            # The parent `id` is a URL. The short `col_…` form keeps the member path one segment.
            resolve_field="short_id",
            include_from_parent=["id"],
            parent_field_renames={"id": "collection_id"},
            parent_params={"cursor": "*"},
            child_params={"cursor": "*"},
            # A collection deleted or made private after the parent page listed it answers 404
            # (`collection_not_found`). Skip it instead of failing the whole table.
            child_response_actions=[{"status_code": 404, "action": "ignore"}],
        ),
    ),
}

ENDPOINTS = tuple(OPENALEX_ENDPOINTS.keys())

# OpenAlex gates its record-modification filters (`from_updated_date`, `from_created_date`) and
# `sort=updated_date` behind a Premium, Institutional or Partner plan — a free key gets
# "Plan upgrade required" back. `from_publication_date` is free, so `works` is the one table
# with a usable server-side timestamp filter. It tracks when a paper was published rather than
# when OpenAlex last revised it, so an incremental run picks up newly published work but not
# late edits to older records; full refresh those when you need the corrections. Incremental
# runs also cap the window at today, because OpenAlex carries future publication dates and one
# of those rows would otherwise checkpoint a watermark nothing can lower again.
#
# `locations` filters on `ingested_at`, the time OpenAlex fetched the copy, which is also free.
# New copies always carry it, so an incremental run picks up newly harvested copies. Older copies
# without it only arrive through the first run or a full refresh.
INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    "works": [incremental_field("publication_date", IncrementalFieldType.Date)],
    "locations": [incremental_field("ingested_at", IncrementalFieldType.DateTime)],
}
