import pytest

from parameterized import parameterized

from products.customer_analytics.backend.logic.custom_property_definitions import (
    InvalidCustomPropertyOptions,
    create_custom_property_key,
    normalize_options,
)
from products.customer_analytics.backend.models import DisplayType


def test_non_select_types_never_store_options():
    assert normalize_options(DisplayType.TEXT, [{"id": "x", "label": "A", "color": "preset-1"}]) is None


def test_select_keeps_sent_ids_and_assigns_missing_ones():
    result = normalize_options(
        DisplayType.SELECT,
        [
            {"id": "opt-1", "label": " Enterprise ", "color": "preset-1"},
            {"label": "Startup", "color": "preset-2"},
        ],
        existing_ids=frozenset({"opt-1"}),
    )

    assert result is not None
    assert result[0] == {"id": "opt-1", "label": "Enterprise", "color": "preset-1"}
    assert result[1]["label"] == "Startup"
    assert result[1]["id"]


@parameterized.expand(
    [
        ("no_options", None, "A select property needs at least one option."),
        ("empty_options", [], "A select property needs at least one option."),
        ("blank_label", [{"label": "  ", "color": "preset-1"}], "Option labels can't be blank."),
        (
            "duplicate_label",
            [{"label": "A", "color": "preset-1"}, {"label": "A", "color": "preset-2"}],
            "Duplicate option label: 'A'.",
        ),
        (
            "duplicate_after_trim",
            [{"label": "A", "color": "preset-1"}, {"label": " A ", "color": "preset-2"}],
            "Duplicate option label: 'A'.",
        ),
        ("invalid_color", [{"label": "A", "color": "chartreuse"}], "Invalid option color: 'chartreuse'."),
        (
            "unknown_id",
            [{"id": "made-up", "label": "A", "color": "preset-1"}],
            "Option ids are assigned by the server; omit them for new options.",
        ),
    ]
)
def test_select_rejects_invalid_options(_name, options, expected_error):
    with pytest.raises(InvalidCustomPropertyOptions) as err:
        normalize_options(DisplayType.SELECT, options)

    assert str(err.value) == expected_error


def test_select_rejects_the_same_existing_id_sent_twice():
    options = [
        {"id": "opt-1", "label": "A", "color": "preset-1"},
        {"id": "opt-1", "label": "B", "color": "preset-2"},
    ]

    with pytest.raises(InvalidCustomPropertyOptions) as err:
        normalize_options(DisplayType.SELECT, options, existing_ids=frozenset({"opt-1"}))

    assert str(err.value) == "Duplicate option id: 'opt-1'."


@parameterized.expand(
    [
        ("spaces_and_case", "Renewal Date", "renewal_date"),
        ("punctuation_runs", "  ARR (USD) -- 2025!", "arr_usd_2025"),
        ("accents", "Último contacto", "ultimo_contacto"),
        ("leading_digit", "2025 ARR", "_2025_arr"),
        ("no_ascii_characters", "💰", "property"),
    ]
)
def test_create_custom_property_key(_name, name, expected_key):
    assert create_custom_property_key(name) == expected_key
