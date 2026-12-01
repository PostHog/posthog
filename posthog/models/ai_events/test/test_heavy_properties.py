import pytest

from posthog.clickhouse.property_groups import large_ai_properties
from posthog.models.ai_events.sql import AI_EVENTS_MV_SQL, HEAVY_AI_PROPERTIES

from products.ai_observability.backend.facade.limits import get_ai_event_limits


@pytest.mark.parametrize("property_name", HEAVY_AI_PROPERTIES)
def test_every_heavy_property_has_a_dedicated_column_extraction(property_name):
    assert f"JSONExtractRaw(src.properties, '{property_name}')" in AI_EVENTS_MV_SQL()


def test_property_group_exclusions_match_the_heavy_property_list():
    assert set(large_ai_properties) == set(get_ai_event_limits().heavy_properties)
