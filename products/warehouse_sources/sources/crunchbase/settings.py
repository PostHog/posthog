from dataclasses import dataclass, field

from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType

# Every collection's search supports a server-side updated_at gte predicate
# ordered ascending, so the incremental menu is shared.
_UPDATED_AT_INCREMENTAL_FIELDS: list[IncrementalField] = [
    {
        "label": "updated_at",
        "type": IncrementalFieldType.DateTime,
        "field": "updated_at",
        "field_type": IncrementalFieldType.DateTime,
    },
]

# Searches return only the fields you ask for, so each collection enumerates a
# conservative set of well-documented field_ids (unknown ids 400 the request).
_COMMON_FIELD_IDS = ["identifier", "created_at", "updated_at"]


@dataclass(frozen=False)
class CrunchbaseEndpointConfig:
    name: str
    # Collection slug in POST /v4/data/searches/{collection}.
    collection: str
    field_ids: list[str] = field(default_factory=lambda: list(_COMMON_FIELD_IDS))
    primary_key: str = "uuid"
    incremental_fields: list[IncrementalField] = field(default_factory=lambda: list(_UPDATED_AT_INCREMENTAL_FIELDS))
    # Every entity carries an immutable created_at.
    partition_key: str = "created_at"


CRUNCHBASE_ENDPOINTS: dict[str, CrunchbaseEndpointConfig] = {
    "organizations": CrunchbaseEndpointConfig(
        name="organizations",
        collection="organizations",
        field_ids=[
            *_COMMON_FIELD_IDS,
            "short_description",
            "website_url",
            "founded_on",
            "categories",
            "location_identifiers",
            "funding_total",
            "num_employees_enum",
            "operating_status",
        ],
    ),
    "people": CrunchbaseEndpointConfig(
        name="people",
        collection="people",
        field_ids=[*_COMMON_FIELD_IDS, "first_name", "last_name"],
    ),
    "funding_rounds": CrunchbaseEndpointConfig(
        name="funding_rounds",
        collection="funding_rounds",
        field_ids=[
            *_COMMON_FIELD_IDS,
            "announced_on",
            "investment_type",
            "money_raised",
            "funded_organization_identifier",
            "num_investors",
        ],
    ),
    "acquisitions": CrunchbaseEndpointConfig(
        name="acquisitions",
        collection="acquisitions",
        field_ids=[*_COMMON_FIELD_IDS, "announced_on", "acquirer_identifier", "acquiree_identifier", "price"],
    ),
    "investments": CrunchbaseEndpointConfig(
        name="investments",
        collection="investments",
        field_ids=[
            *_COMMON_FIELD_IDS,
            "announced_on",
            "investor_identifier",
            "funding_round_identifier",
            "money_invested",
        ],
    ),
    "ipos": CrunchbaseEndpointConfig(
        name="ipos",
        collection="ipos",
        field_ids=[*_COMMON_FIELD_IDS, "went_public_on", "stock_symbol", "money_raised", "valuation"],
    ),
    "funds": CrunchbaseEndpointConfig(
        name="funds",
        collection="funds",
        field_ids=[*_COMMON_FIELD_IDS, "announced_on", "money_raised", "name"],
    ),
    "jobs": CrunchbaseEndpointConfig(
        name="jobs",
        collection="jobs",
        field_ids=[
            *_COMMON_FIELD_IDS,
            "person_identifier",
            "organization_identifier",
            "title",
            "job_type",
            "is_current",
            "started_on",
            "ended_on",
            "short_description",
        ],
    ),
    "categories": CrunchbaseEndpointConfig(
        name="categories",
        collection="categories",
        field_ids=[*_COMMON_FIELD_IDS, "name", "category_groups", "naics_code"],
    ),
    "category_groups": CrunchbaseEndpointConfig(
        name="category_groups",
        collection="category_groups",
        field_ids=[*_COMMON_FIELD_IDS, "name", "categories"],
    ),
    "locations": CrunchbaseEndpointConfig(
        name="locations",
        collection="locations",
        field_ids=[
            *_COMMON_FIELD_IDS,
            "name",
            "permalink",
            "location_type",
            "country_code",
            "region_code",
            "locations",
        ],
    ),
    "ownerships": CrunchbaseEndpointConfig(
        name="ownerships",
        collection="ownerships",
        field_ids=[
            *_COMMON_FIELD_IDS,
            "name",
            "owner_identifier",
            "ownee_identifier",
            "ownership_type",
            "rank",
        ],
    ),
    "degrees": CrunchbaseEndpointConfig(
        name="degrees",
        collection="degrees",
        field_ids=[
            *_COMMON_FIELD_IDS,
            "person_identifier",
            "school_identifier",
            "type_name",
            "subject",
            "started_on",
            "completed_on",
        ],
    ),
    "press_references": CrunchbaseEndpointConfig(
        name="press_references",
        collection="press_references",
        field_ids=[
            *_COMMON_FIELD_IDS,
            "title",
            "url",
            "author",
            "publisher",
            "posted_on",
            "language",
            "activity_entities",
        ],
    ),
    "addresses": CrunchbaseEndpointConfig(
        name="addresses",
        collection="addresses",
        field_ids=[
            *_COMMON_FIELD_IDS,
            "name",
            "street_1",
            "street_2",
            "postal_code",
            "region_code",
            "country_code",
            "location_identifiers",
            "headquartered_organization_identifier",
        ],
    ),
    # Principals merge organizations and people, so investor references on
    # investments and funding rounds resolve against one table.
    "principals": CrunchbaseEndpointConfig(
        name="principals",
        collection="principals",
        field_ids=[
            *_COMMON_FIELD_IDS,
            "entity_def_id",
            "facet_ids",
            "name",
            "permalink",
            "short_description",
            "website_url",
            "location_identifiers",
            "first_name",
            "last_name",
            "primary_job_title",
            "primary_organization",
        ],
    ),
    "events": CrunchbaseEndpointConfig(
        name="events",
        collection="events",
        field_ids=[
            *_COMMON_FIELD_IDS,
            "name",
            "short_description",
            "event_type",
            "starts_on",
            "ends_on",
            "venue_name",
            "location_identifiers",
            "organizer_identifiers",
            "categories",
            "event_url",
        ],
    ),
    "event_appearances": CrunchbaseEndpointConfig(
        name="event_appearances",
        collection="event_appearances",
        field_ids=[
            *_COMMON_FIELD_IDS,
            "name",
            "short_description",
            "appearance_type",
            "event_identifier",
            "participant_identifier",
            "event_starts_on",
            "event_location_identifiers",
        ],
    ),
}

ENDPOINTS = tuple(CRUNCHBASE_ENDPOINTS.keys())

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in CRUNCHBASE_ENDPOINTS.items() if config.incremental_fields
}
