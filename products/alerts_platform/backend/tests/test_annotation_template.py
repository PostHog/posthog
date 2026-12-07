import tracemalloc

import pytest

from parameterized import parameterized

from products.alerts_platform.backend.logic.annotation_template import LabelsData, TemplateError, parse, render

_LABELS = {"service": "checkout", "environment": "staging-prod-eu", "bytes": "5767168"}


# Each expected output is what Prometheus's template expander (Go text/template) printed for the
# same template, labels and value. None means Go failed too.
@parameterized.expand(
    [
        ("label_and_value", "{{ $labels.service }} is at {{ $value }}", 312.0, "checkout is at 312"),
        (
            "value_prints_as_go_does",
            "{{ $value }}|{{ print 1234567.0 }}|{{ print 0.00001 }}|{{ print 100.0 }}",
            0.1234567,
            "0.1234567|1.234567e+06|1e-05|100",
        ),
        (
            "humanize",
            "{{ $value | humanize }}|{{ humanize 0.00123 }}|{{ humanize -1500 }}|{{ humanize 0 }}",
            1234567.0,
            "1.235M|1.23m|-1.5k|0",
        ),
        ("humanize1024", "{{ $labels.bytes | humanize1024 }}B|{{ humanize1024 1 }}", 0.0, "5.5MiB|1"),
        (
            "humanize_duration",
            "{{ $value | humanizeDuration }}|{{ humanizeDuration 59.9 }}|{{ humanizeDuration 0.0025 }}|{{ humanizeDuration -3725 }}",
            262923.5,
            "3d 1h 2m 3s|59.9s|2.5ms|-1h 2m 5s",
        ),
        ("humanize_percentage", "{{ $value | humanizePercentage }}", 0.87654, "87.65%"),
        (
            "printf",
            '{{ $value | printf "%.0f" }}%|{{ printf "%5.1f|%-6s|%06.2f|%+d|%x|%q|%e" $value "ab" $value 5 255 "hi" $value }}',
            12.3456,
            '12%| 12.3|ab    |012.35|+5|ff|"hi"|1.234560e+01',
        ),
        (
            "printf_misuse_shows_as_go_shows_it",
            '{{ printf "%d" 1.5 }}|{{ printf "%d %d" 1 }}|{{ printf "%s" 1 2 }}',
            0.0,
            "%!d(float64=1.5)|1 %!d(MISSING)|%!s(int=1)%!(EXTRA int=2)",
        ),
        (
            "printf_argument_index",
            '{{ printf "%[1]s/%[1]s|%[3]s" $labels.service }}',
            0.0,
            "checkout/checkout|%!s(BADINDEX)",
        ),
        (
            "printf_ignores_zero_padding_when_an_integer_has_a_precision",
            '{{ printf "%08.3d|%+08.3d|%08.3f" 5 5 5.0 }}',
            0.0,
            "     005|    +005|0005.000",
        ),
        ("printf_reads_past_an_unknown_verb", '{{ printf "5%) of %s" "x" }}', 0.0, "5%!)(string=x) of %!s(MISSING)"),
        (
            "re_replace_all",
            '{{ reReplaceAll "^staging-" "st-" $labels.environment }}|{{ reReplaceAll "(\\\\w+)-(\\\\w+)$" "${2}_$1" "a-b" }}',
            0.0,
            "st-prod-eu|b_a",
        ),
        (
            "re_replace_all_named_groups",
            '{{ reReplaceAll "(?P<first>\\\\w+)-(?P<second>\\\\w+)" "${second}_${first}${missing}$9" "a-b c-d" }}',
            0.0,
            "b_a d_c",
        ),
        (
            "re_replace_all_reads_a_leading_zero_or_letter_as_a_name",
            '{{ reReplaceAll "(a)" "[$01][$1é][$1]" "a" }}',
            0.0,
            "[][][a]",
        ),
        ("re_replace_all_refuses_a_group_name_go_refuses", '{{ reReplaceAll "(?P<é>a)" "x" "a" }}', 0.0, None),
        ("re_replace_all_skips_an_empty_match_after_a_match", '{{ reReplaceAll "x*" "-" "abxd" }}', 0.0, "-a-b-d-"),
        (
            "if_else_if_else",
            '{{ if eq $labels.environment "staging-prod-us" }}us{{ else if eq $labels.environment "staging-prod-eu" }}eu{{ else }}other{{ end }}',
            0.0,
            "eu",
        ),
        (
            "missing_label_is_empty_and_false",
            "[{{ $labels.region }}]{{ if $labels.region }}yes{{ else }}no{{ end }}",
            0.0,
            "[]no",
        ),
        (
            "with_sets_dot",
            "{{ with $labels.service }}[{{ . }}]{{ end }}{{ with $labels.region }}x{{ else }}none{{ end }}",
            0.0,
            "[checkout]none",
        ),
        (
            "with_labels_sets_dot_to_the_labels",
            "{{ with $labels }}{{ .service }}{{ end }}|{{ with .Labels }}{{ .service }}{{ end }}",
            0.0,
            "checkout|checkout",
        ),
        ("dot_fields", "{{ .Labels.service }} {{ .Value }} {{ $.Labels.service }}", 2.5, "checkout 2.5 checkout"),
        (
            "trim_markers_and_comments",
            "a  {{- $labels.service -}}  b {{/* note */}}c {{- /* note */ -}} d",
            0.0,
            "acheckoutb cd",
        ),
        (
            "logic_and_comparison",
            '{{ and 1 0 }}|{{ or "" "x" }}|{{ not 0 }}|{{ len "héllo" }}|{{ if and (ne $labels.service "") (gt (len $labels.service) 3) }}long{{ end }}|{{ lt "a" "b" }}',
            0.0,
            "0|x|true|6|long|true",
        ),
        (
            "case_and_match",
            '{{ toUpper $labels.service }} {{ toLower "ABC" }} {{ match "^check" $labels.service }} {{ toUpper "straße" }}',
            0.0,
            "CHECKOUT abc true STRAßE",
        ),
        (
            "literals",
            '{{ 0x1F }} {{ 017 }} {{ -3 }} {{ 1e3 }} {{ "a\\tb\\u00e9" }} {{ `raw }}` }} {{ printf "}}" }}',
            0.0,
            "31 15 -3 1000 a\tbé raw }} }}",
        ),
        (
            "group_number_too_long_to_convert_is_empty",
            '{{ reReplaceAll "^" (printf "$9' + "%01000d" * 5 + '" 0 0 0 0 0) "x" }}',
            0.0,
            "x",
        ),
        ("width_too_long_to_convert", '{{ printf (printf "%%9' + "%01000d" * 5 + 'd" 0 0 0 0 0) 1 }}', 0.0, None),
        ("int_and_float_do_not_compare", "{{ if gt $value 0 }}up{{ end }}", 1.0, None),
        ("humanize_needs_a_number", "{{ humanize $labels.service }}", 0.0, None),
    ]
)
def test_a_template_renders_as_prometheus_renders_it(
    _name: str, template: str, value: float, expected: str | None
) -> None:
    data = LabelsData(labels=_LABELS, value=value)
    if expected is None:
        with pytest.raises(TemplateError):
            render(parse(template).nodes, data=data)
    else:
        assert render(parse(template).nodes, data=data) == expected


@parameterized.expand(
    [
        ("loop", "{{ range $labels }}x{{ end }}"),
        ("assignment", "{{ $x := 1 }}"),
        ("external_labels", "{{ $externalLabels.environment }}"),
        ("query", '{{ query "up" }}'),
        ("unclosed_action", "{{ $value"),
        ("unclosed_if", "{{ if $value }}x"),
        ("stray_end", "x{{ end }}"),
        ("deep_nesting", "{{ " + "(" * 40 + "1" + ")" * 40 + " }}"),
        ("empty_action", "a{{ }}b"),
        ("number_too_large_for_go", "{{ humanize 1" + "0" * 400 + " }}"),
        ("hex_number_too_large_for_go", "{{ 0x" + "F" * 3600 + " }}"),
    ]
)
def test_a_template_outside_the_subset_does_not_parse(_name: str, template: str) -> None:
    with pytest.raises(TemplateError):
        parse(template)


@parameterized.expand(
    [
        ("replacement_that_multiplies", '{{ reReplaceAll "" "' + "x" * 1000 + '" "' + "y" * 200 + '" }}'),
        ("wide_printf", '{{ printf "%99999999d" 1 }}'),
        (
            "replacement_that_searches_long_text_per_match",
            '{{ reReplaceAll "." "" (printf "' + "%1000s" * 48 + '"' + ' ""' * 48 + ") }}",
        ),
        (
            "replacement_of_groups_the_pattern_lacks",
            '{{ reReplaceAll "." "' + "$9" * 5000 + '" (printf "%1000s%1000s%1000s%1000s" "" "" "" "") }}',
        ),
        (
            "pattern_with_groups_outside_its_program",
            '{{ reReplaceAll (printf "' + "%[1]s" * 600 + '" "(){0}") "" (printf "%1000s" "") }}',
        ),
        ("pattern_too_long_to_compile", '{{ match (printf "' + "%[1]s" * 400 + '" "\\\\pL{0}") "a" }}'),
        (
            "many_distinct_patterns",
            "".join(
                '{{ match (printf "' + str(i).zfill(2) + "%[1]s" * 170 + '" "\\\\pL{0}") "a" }}' for i in range(40)
            ),
        ),
        (
            "replacement_that_copies_many_groups_across_a_long_match",
            '{{ reReplaceAll "' + "(0*)" * 60 + '" "" (printf "' + "%01000d" * 16 + '"' + " 0" * 16 + ") }}",
        ),
        ("pattern_with_a_large_program", '{{ match "' + "(.*)" * 60 + '" "a" }}'),
        (
            "print_that_repeats_a_long_argument",
            '{{ with printf "' + "%1000s" * 60 + '"' + ' "€"' * 60 + " }}{{ print" + " ." * 600 + " }}{{ end }}",
        ),
        (
            "printf_with_many_extra_arguments",
            '{{ with printf "' + "%1000s" * 60 + '"' + ' "€"' * 60 + ' }}{{ printf ""' + " ." * 600 + " }}{{ end }}",
        ),
        (
            "printf_reusing_a_long_format",
            '{{ with printf "%%' + "%01000d" * 30 + 'd"' + " 0" * 30 + " }}" + "{{ printf . 1 }}" * 20 + "{{ end }}",
        ),
        (
            "replacement_reused_for_many_calls",
            '{{ with reReplaceAll "." "$$9" (printf "%1000s" "") }}'
            + '{{ reReplaceAll "^" . "" }}' * 200
            + "{{ end }}",
        ),
        (
            "len_of_a_long_non_ascii_value_measured_many_times",
            '{{ with printf "'
            + "%1000s" * 60
            + '"'
            + ' "€"' * 60
            + " }}"
            + "{{ if len . }}{{ end }}" * 10
            + "{{ end }}",
        ),
        (
            "humanize_reading_a_long_number_many_times",
            '{{ with printf "' + "%01000d" * 60 + '"' + " 0" * 60 + " }}" + "{{ humanize . }}" * 20 + "{{ end }}",
        ),
        ("printf_with_many_unclosed_argument_indexes", '{{ printf (printf "' + "%[1]s" * 200 + '" "%[%[%[%[%[") 1 }}'),
        (
            "eq_comparing_a_long_text_many_times",
            '{{ with printf "%1000s%1000s" "" "" }}{{ eq "' + " " * 1999 + 'x" ' + ". " * 500 + "}}{{ end }}",
        ),
        (
            "printf_that_repeats_a_long_argument",
            '{{ printf "' + "%[1]x" * 600 + '" (printf "' + "%1000s" * 60 + '"' + ' ""' * 60 + ") }}",
        ),
    ]
)
def test_a_render_is_bounded(_name: str, template: str) -> None:
    nodes = parse(template).nodes
    tracemalloc.start()
    try:
        with pytest.raises(TemplateError):
            render(nodes, data=LabelsData(labels={}, value=None))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < 8 * 1024 * 1024


def test_a_check_with_no_value_prints_nothing_where_the_value_goes() -> None:
    template = parse(
        '[{{ $value | humanize }}|{{ printf "%.0f" .Value }}|{{ if $value }}y{{ else }}n{{ end }}'
        "|CPU {{ if gt $value 80.0 }}very {{ end }}high|{{ eq $value 1.0 }} {{ ne $value 1.0 }}]"
    )

    assert render(template.nodes, data=LabelsData(labels={}, value=None)) == "[||n|CPU high|false true]"
