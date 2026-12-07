import pytest

from parameterized import parameterized

from products.alerts_platform.backend.facade.grouping import encoded_length
from products.alerts_platform.backend.logic.rule_metadata import (
    MAX_RULE_LABELS,
    InvalidRuleMetadata,
    render_annotations,
    validate_annotations,
    validate_labels,
)


@parameterized.expand(
    [
        ("one_label", "{{ $labels.service_name }} is down", ["service_name"]),
        ("tight_spacing", "{{$labels.team}}", ["team"]),
        ("two_labels", "{{ $labels.team }}/{{ $labels.env }}", ["team", "env"]),
        ("inside_a_condition", '{{ if eq $labels.team "a" }}a{{ end }}', ["team"]),
        ("as_a_field_of_dot", "{{ .Labels.team | toUpper }}", ["team"]),
        ("as_a_field_inside_with_labels", "{{ with $labels }}{{ .team }}{{ end }}", ["team"]),
        ("inside_with_parenthesized_labels", "{{ with ($labels) }}{{ .team }}{{ end }}", ["team"]),
        ("inside_with_the_alert_data", "{{ with $ }}{{ with .Labels }}{{ .team }}{{ end }}{{ end }}", ["team"]),
    ]
)
def test_a_template_needs_every_label_it_references(_name: str, value: str, referenced: list[str]) -> None:
    validate_annotations({"summary": value}, referenced)
    with pytest.raises(InvalidRuleMetadata):
        validate_annotations({"summary": value}, referenced[1:])


@parameterized.expand(
    [
        ("unsupported_function", '{{ index $labels "team" }}'),
        ("unclosed", "{{ $labels.team is down"),
        ("unclosed_after_a_valid_one", "{{ $value }} then {{ humanize $value"),
        ("invalid_pattern", '{{ reReplaceAll "(" "" $labels.team }}'),
        ("pattern_that_matches_single_bytes", '{{ match "\\\\C" $labels.team }}'),
        ("pattern_that_matches_inside_a_character", '{{ reReplaceAll "\\\\B" "-" $labels.team }}'),
        ("field_the_alert_data_lacks", "{{ .Team }}"),
        ("field_of_a_value_known_only_at_render", "{{ with (or $labels 1) }}{{ .team }}{{ end }}"),
        ("alert_data_printed_whole", "{{ . }}"),
    ]
)
def test_a_template_that_cannot_render_is_refused(_name: str, value: str) -> None:
    with pytest.raises(InvalidRuleMetadata):
        validate_annotations({"summary": value}, {"team"})


@parameterized.expand(
    [
        ("dotted_name", {"service.name": "api"}),
        ("leading_digit", {"1team": "api"}),
        ("reserved_prefix", {"posthog_team": "api"}),
        ("blank_value", {"team": " "}),
        ("unstorable_value", {"team": "a\x00b"}),
        ("unencodable_name", {"te\ud800am": "api"}),
        ("too_many", {f"label_{index}": "x" for index in range(MAX_RULE_LABELS + 1)}),
    ]
)
def test_an_invalid_label_is_refused(_name: str, labels: dict[str, str]) -> None:
    with pytest.raises(InvalidRuleMetadata):
        validate_labels(labels)


@parameterized.expand(
    [
        ("path", "https://runbooks.example.com/{{ $labels.team }}"),
        ("host_from_constants", 'https://grafana.{{ if eq "prod-us" "prod-eu" }}eu{{ else }}us{{ end }}.example.com/d'),
    ]
)
def test_a_link_may_template_its_path_and_a_constant_host(_name: str, value: str) -> None:
    validate_annotations({"runbook_url": value}, {"team"})


@parameterized.expand(
    [
        ("templated_scheme", "{{ $labels.team }}"),
        ("templated_host", "https://{{ $labels.team }}/runbook"),
        ("templated_subdomain", "https://{{ $labels.team }}.example.com/runbook"),
        ("backslash_for_a_host", "https://\\/{{ $labels.team }}"),
        ("backslash_before_credentials", "https://runbooks.example\\@{{ $labels.team }}/d"),
        ("credentials_before_the_host", "https://user@{{ $labels.team }}/runbook"),
        ("host_from_a_function_of_a_label", 'https://{{ reReplaceAll "a" "b" $labels.team }}.example.com/'),
        ("constant_host_with_a_slash", 'https://{{ "evil.example/x" }}.example.com/'),
    ]
)
def test_a_link_may_not_template_its_site(_name: str, value: str) -> None:
    with pytest.raises(InvalidRuleMetadata):
        validate_annotations({"runbook_url": value}, {"team"})


@parameterized.expand(
    [
        ("label", "summary", "{{ $labels.service }} is down", "checkout is down"),
        ("value", "summary", "{{$value}} errors", "312 errors"),
        ("function", "summary", "{{ $value | humanize }} errors", "312 errors"),
        ("condition", "summary", '{{ if eq $labels.service "checkout" }}shop{{ else }}other{{ end }}', "shop"),
        (
            "link_quotes_what_an_action_prints_but_not_its_own_text",
            "runbook_url",
            "https://r.example.com/{{ if $labels.service }}team/a?b{{ end }}/{{ $labels.path }}",
            "https://r.example.com/team/a?b/a%2F..%3Fx%3D1",
        ),
        ("label_the_group_lacks", "summary", "{{ $labels.region }} is down", " is down"),
        (
            "link_value_cannot_leave_the_path",
            "runbook_url",
            "https://r.example.com/{{ $labels.path }}",
            "https://r.example.com/a%2F..%3Fx%3D1",
        ),
        ("template_that_no_longer_validates", "summary", "{{ query $value }}", None),
        ("template_that_fails_for_this_group", "summary", "{{ humanize $labels.service }}", None),
        ("template_that_prints_a_nul", "summary", '{{ "a\\x00b" }}', None),
        ("link_value_that_climbs_the_path", "runbook_url", "https://r.example.com/a/{{ $labels.up }}/b", None),
        (
            "link_value_beside_an_encoded_dot",
            "runbook_url",
            "https://r.example.com/a/%2E{{ $labels.dot }}/b",
            None,
        ),
        ("link_value_beside_a_dot", "runbook_url", "https://r.example.com/a/{{ $labels.dot }}./b", None),
        ("link_value_after_a_backslash", "runbook_url", "https://r.example.com/a\\{{ $labels.up }}/b", None),
        ("link_value_after_a_tab", "runbook_url", "https://r.example.com/a/\t{{ $labels.up }}/b", None),
    ]
)
def test_an_annotation_renders_from_its_group(_name: str, name: str, template: str, expected: str | None) -> None:
    rendered = render_annotations(
        {name: template},
        labels={"service": "checkout", "path": "a/..?x=1", "up": "..", "dot": "."},
        value=312.0,
    )

    assert rendered.get(name) == expected


def test_an_annotation_that_renders_too_long_stays_within_the_stored_size() -> None:
    repeated = "{{ $labels.long }}" * 200

    rendered = render_annotations(
        {"summary": repeated, "runbook_url": f"https://r.example.com/{repeated}"},
        labels={"long": "x" * 256},
        value=None,
    )

    assert encoded_length(rendered["summary"]) <= 4096
    assert rendered["summary"].endswith("…")
    assert "runbook_url" not in rendered


_REUSED_FORMAT = '{{ with printf "%%' + "%01000d" * 30 + 'd"' + " 0" * 30 + " }}" + "{{ printf . 1 }}" * 5 + "{{ end }}"
# Quoting fails on the output limit, but only after it has walked the whole value.
_QUOTED_LONG_VALUE = '{{ with printf "' + "%1000s" * 60 + '"' + ' "x"' * 60 + ' }}{{ printf "%q" . }}{{ end }}'


@parameterized.expand(
    [
        ("reused_format", {"first": _REUSED_FORMAT, "second": _REUSED_FORMAT}, {"first": "11111"}),
        ("quoting", {**{f"quote_{index}": _QUOTED_LONG_VALUE for index in range(5)}, "last": '{{ printf "ok" }}'}, {}),
    ]
)
def test_annotations_of_one_notification_share_one_work_limit(
    _name: str, annotations: dict[str, str], expected: dict[str, str]
) -> None:
    rendered = render_annotations(annotations, labels={}, value=None)

    assert rendered == expected
