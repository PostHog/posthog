"""Canonical, documentation-sourced descriptions for Crunchbase endpoints and columns.

Sourced from the official Crunchbase Data API v4 reference
(https://data.crunchbase.com/docs). Keyed by the endpoint names in `settings.py`
`CRUNCHBASE_ENDPOINTS`, which match the `ExternalDataSchema.name` of a synced Crunchbase table.
Column names mirror the `field_ids` requested per collection in `settings.py`. Columns absent here
fall back to LLM enrichment.
"""

from products.warehouse_sources.sources.sdk import CanonicalDescriptions

# Fields shared by every Crunchbase entity; merged into each entry so we don't repeat them.
_COMMON_COLUMNS = {
    "uuid": "Unique identifier for the entity.",
    "identifier": "Human-readable reference to the entity, including its name and permalink.",
    "created_at": "Date and time the entity was created in Crunchbase.",
    "updated_at": "Date and time the entity was last updated in Crunchbase.",
}


def _columns(**overrides: str) -> dict[str, str]:
    return {**_COMMON_COLUMNS, **overrides}


CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "organizations": {
        "description": "A company or organization profile in Crunchbase.",
        "docs_url": "https://data.crunchbase.com/docs/crunchbase-basic-getting-started",
        "columns": _columns(
            short_description="Brief summary of what the organization does.",
            website_url="Primary website URL of the organization.",
            founded_on="Date the organization was founded.",
            categories="Industry categories the organization belongs to.",
            location_identifiers="Locations associated with the organization (city, region, country).",
            funding_total="Total funding the organization has raised across all rounds.",
            num_employees_enum="Bucketed range of the organization's employee count.",
            operating_status="Operating status of the organization (e.g. active, closed).",
        ),
    },
    "people": {
        "description": "A person profile in Crunchbase, such as a founder, executive, or investor.",
        "docs_url": "https://data.crunchbase.com/docs/crunchbase-basic-getting-started",
        "columns": _columns(
            first_name="First name of the person.",
            last_name="Last name of the person.",
        ),
    },
    "funding_rounds": {
        "description": "A funding round raised by an organization in Crunchbase.",
        "docs_url": "https://data.crunchbase.com/docs/crunchbase-basic-getting-started",
        "columns": _columns(
            announced_on="Date the funding round was announced.",
            investment_type="Type of the funding round (e.g. seed, series_a, series_b).",
            money_raised="Total amount of money raised in the funding round.",
            funded_organization_identifier="The organization that raised the funding round.",
            num_investors="Number of investors that participated in the funding round.",
        ),
    },
    "acquisitions": {
        "description": "An acquisition of one organization by another in Crunchbase.",
        "docs_url": "https://data.crunchbase.com/docs/crunchbase-basic-getting-started",
        "columns": _columns(
            announced_on="Date the acquisition was announced.",
            acquirer_identifier="The organization that made the acquisition.",
            acquiree_identifier="The organization that was acquired.",
            price="Price paid for the acquisition.",
        ),
    },
    "investments": {
        "description": "An investment made by an investor into a funding round in Crunchbase.",
        "docs_url": "https://data.crunchbase.com/docs/crunchbase-basic-getting-started",
        "columns": _columns(
            announced_on="Date the investment was announced.",
            investor_identifier="The investor that made the investment.",
            funding_round_identifier="The funding round the investment was part of.",
            money_invested="Amount of money invested.",
        ),
    },
    "ipos": {
        "description": "An initial public offering (IPO) by an organization in Crunchbase.",
        "docs_url": "https://data.crunchbase.com/docs/crunchbase-basic-getting-started",
        "columns": _columns(
            went_public_on="Date the organization went public.",
            stock_symbol="Stock ticker symbol assigned at the IPO.",
            money_raised="Amount of money raised in the IPO.",
            valuation="Valuation of the organization at the IPO.",
        ),
    },
    "funds": {
        "description": "A fund raised by an investment firm in Crunchbase.",
        "docs_url": "https://data.crunchbase.com/docs/crunchbase-basic-getting-started",
        "columns": _columns(
            announced_on="Date the fund was announced.",
            money_raised="Total amount of money raised by the fund.",
            name="Name of the fund.",
        ),
    },
    "jobs": {
        "description": "A role held by a person at an organization in Crunchbase, past or present.",
        "docs_url": "https://data.crunchbase.com/docs/crunchbase-basic-getting-started",
        "columns": _columns(
            person_identifier="The person who holds or held the job.",
            organization_identifier="The organization the job is at.",
            title="Job title the person holds or held.",
            job_type="Seniority category of the job (e.g. executive, board_member, advisor).",
            is_current="Whether the person still holds the job.",
            started_on="Date the person started the job.",
            ended_on="Date the person left the job.",
            short_description="Brief summary of the job.",
        ),
    },
    "categories": {
        "description": "An industry category that organizations are tagged with in Crunchbase.",
        "docs_url": "https://data.crunchbase.com/docs/crunchbase-basic-getting-started",
        "columns": _columns(
            name="Name of the category.",
            category_groups="Category groups the category rolls up into.",
            naics_code="North American Industry Classification System code for the category.",
        ),
    },
    "category_groups": {
        "description": "A broad industry grouping that Crunchbase categories roll up into.",
        "docs_url": "https://data.crunchbase.com/docs/crunchbase-basic-getting-started",
        "columns": _columns(
            name="Name of the category group.",
            categories="Categories that belong to the group.",
        ),
    },
    "locations": {
        "description": "A place in the Crunchbase location hierarchy, such as a city, region, or country.",
        "docs_url": "https://data.crunchbase.com/docs/crunchbase-basic-getting-started",
        "columns": _columns(
            name="Name of the location.",
            permalink="Crunchbase permalink of the location.",
            location_type="Level of the location in the hierarchy (e.g. city, region, country, continent).",
            country_code="Three-letter country code of the location.",
            region_code="Region code of the location.",
            locations="Parent locations that contain this location.",
        ),
    },
    "ownerships": {
        "description": "A parent/subsidiary relationship between two organizations in Crunchbase.",
        "docs_url": "https://data.crunchbase.com/docs/crunchbase-basic-getting-started",
        "columns": _columns(
            name="Name of the ownership relationship.",
            owner_identifier="The parent organization in the relationship.",
            ownee_identifier="The subsidiary organization in the relationship.",
            ownership_type="Nature of the relationship (e.g. subsidiary, affiliated_company, division).",
            rank="Crunchbase rank of the ownership relationship.",
        ),
    },
    "degrees": {
        "description": "An education record linking a person to the school that awarded them a degree in Crunchbase.",
        "docs_url": "https://data.crunchbase.com/reference/searchdegrees",
        "columns": _columns(
            person_identifier="The person that received the degree.",
            school_identifier="The school that awarded the degree.",
            type_name="Type of degree the person received.",
            subject="Subject or major the person focused the degree on.",
            started_on="Date the degree was started, with its precision.",
            completed_on="Date the degree was completed, with its precision.",
        ),
    },
    "press_references": {
        "description": "A news article that mentions Crunchbase entities such as organizations or people.",
        "docs_url": "https://data.crunchbase.com/reference/searchpressreferences",
        "columns": _columns(
            title="Title of the article.",
            url="Link to the article.",
            author="Author of the article.",
            publisher="Publisher of the article.",
            posted_on="Date the article was posted.",
            language="Lowercase ISO 639-1 language code of the article.",
            activity_entities="Entities mentioned in the article.",
        ),
    },
    "addresses": {
        "description": "A structured street address in Crunchbase, such as an organization's headquarters or an event venue.",
        "docs_url": "https://data.crunchbase.com/reference/searchaddresses",
        "columns": _columns(
            name="Descriptive name of the address (e.g. Headquarters, London Office).",
            street_1="Street address of the location.",
            street_2="Second line of the street address.",
            postal_code="Postal code of the address.",
            region_code="Region code of the address.",
            country_code="Country code of the address.",
            location_identifiers="City, region and country the address is located in.",
            headquartered_organization_identifier="The organization that is headquartered at this address.",
        ),
    },
    "principals": {
        "description": "An organization or a person in Crunchbase, as one entity that can be an investor, founder or event participant.",
        "docs_url": "https://data.crunchbase.com/reference/searchprincipals",
        "columns": _columns(
            entity_def_id="Type of the principal: organization or person.",
            facet_ids="Facets of the principal (e.g. company, investor, school).",
            name="Name of the organization or person.",
            permalink="URL-safe unique name of the principal in Crunchbase.",
            short_description="Short description of the organization or person.",
            website_url="Link to the homepage of the principal.",
            location_identifiers="Where the organization is headquartered or the person is located.",
            first_name="First name of a person.",
            last_name="Last name of a person.",
            primary_job_title="The person's primary job title (e.g. CEO, Product Manager).",
            primary_organization="The organization of the person's primary job.",
        ),
    },
    "events": {
        "description": "An event in Crunchbase, such as a conference, meetup or hackathon.",
        "docs_url": "https://data.crunchbase.com/reference/searchevents",
        "columns": _columns(
            name="Name of the event.",
            short_description="Short description of the event.",
            event_type="Type of event (e.g. conference, meetup, hackathon).",
            starts_on="Start date of the event.",
            ends_on="End date of the event.",
            venue_name="Name of the event venue.",
            location_identifiers="Location of the event (e.g. San Francisco, Europe).",
            organizer_identifiers="The organizers of the event.",
            categories="Industry categories of the event.",
            event_url="Link to the main event page.",
        ),
    },
    "event_appearances": {
        "description": "The participation of an organization or a person in an event in Crunchbase.",
        "docs_url": "https://data.crunchbase.com/reference/searcheventappearances",
        "columns": _columns(
            name="Name of the event appearance.",
            short_description="Short description of how the organization or person takes part in the event.",
            appearance_type="How the participant takes part (exhibitor, speaker, sponsor, organizer or contestant).",
            event_identifier="The event.",
            participant_identifier="The organization or person that takes part in the event.",
            event_starts_on="Start date of the event.",
            event_location_identifiers="Location of the event.",
        ),
    },
}
