from posthog.taxonomy.taxonomy import (
    CAMPAIGN_PROPERTIES,
    CORE_FILTER_DEFINITIONS_BY_GROUP,
    SESSION_INITIAL_PROPERTIES_ADAPTED_FROM_EVENTS,
)


def test_event_properties_includes_campaign_properties() -> None:
    keys = CORE_FILTER_DEFINITIONS_BY_GROUP["event_properties"].keys()
    for campaign_param in CAMPAIGN_PROPERTIES:
        assert campaign_param in keys


def test_initial_person_properties_set_up_correctly() -> None:
    assert (
        CORE_FILTER_DEFINITIONS_BY_GROUP["person_properties"]["$initial_referring_domain"]["label"]
        == "Initial referring domain"
    )


def test_should_have_a_session_referring_domain_property() -> None:
    prop = CORE_FILTER_DEFINITIONS_BY_GROUP["session_properties"]["$entry_referring_domain"]
    assert prop["label"] == "Entry referring domain"


def test_should_have_every_property_in_session_adopted_from_person() -> None:
    session_props = CORE_FILTER_DEFINITIONS_BY_GROUP["session_properties"].keys()
    for prop in SESSION_INITIAL_PROPERTIES_ADAPTED_FROM_EVENTS:
        assert f"$entry_{prop.replace('$', '')}" in session_props


def test_mcp_properties_mirrors_every_mcp_event_property() -> None:
    expected = {key for key in CORE_FILTER_DEFINITIONS_BY_GROUP["event_properties"] if key.startswith("$mcp_")}
    assert expected, "expected $mcp_* keys in event_properties"
    assert set(CORE_FILTER_DEFINITIONS_BY_GROUP["mcp_properties"]) == expected


def test_event_properties_includes_pageview_title_and_navigation_type() -> None:
    event_props = CORE_FILTER_DEFINITIONS_BY_GROUP["event_properties"]
    assert event_props["title"]["label"] == "Page title"
    assert event_props["navigation_type"]["label"] == "Navigation type"
    # Both are posthog-js SDK properties without a `$` prefix, so the taxonomy is what
    # classifies them as PostHog properties for the hide toggle and data management filters.
    assert "title" in CORE_FILTER_DEFINITIONS_BY_GROUP["person_properties"]
    assert "navigation_type" in CORE_FILTER_DEFINITIONS_BY_GROUP["person_properties"]
