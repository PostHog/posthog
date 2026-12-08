from typing import Any

from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized

from products.messaging.backend.provider_imports import brevo_templates
from products.messaging.backend.provider_imports.brevo_templates import convert_email, convert_text


class TestBrevoTemplateLanguage(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "contact_attribute_with_fallback",
                '<p>Hi {{ contact.FIRSTNAME | default:"there" }}</p>',
                '<p>Hi {{ person.properties.first_name | default: "there" }}</p>',
            ),
            ("custom_attribute", "{{contact.COMPANY|upper}}", "{{ person.properties.COMPANY | upcase }}"),
            ("spaced_filter", '{{ contact.X | default : "a" }}', '{{ person.properties.X | default: "a" }}'),
            ("param", '<a href="{{ params.URL }}">x</a>', '<a href="{{ variables.URL }}">x</a>'),
            ("nested_param", "{{ params.order.id }}", "{{ variables.order.id }}"),
            ("safe_param", "{{ params.BODY | safe }}", "{{ variables.BODY | raw }}"),
            # A person can set their own properties, so a value marked safe in Brevo is still escaped.
            ("safe_contact_attribute", "{{ contact.BIO | safe }}", "{{ person.properties.BIO }}"),
            ("unsubscribe", '<a href="{{ unsubscribe }}">u</a>', '<a href="{{ unsubscribe_url }}">u</a>'),
            (
                "condition",
                '{% if params.PLAN == "Pro" %}A{% elif params.PLAN %}B{% else %}C{% endif %}',
                '{% if variables.PLAN == "Pro" %}A{% elsif variables.PLAN and variables.PLAN != empty and '
                "variables.PLAN != 0 %}B{% else %}C{% endif %}",
            ),
            # Brevo's trim markers only remove whitespace, so the condition still guards its section.
            (
                "trim_markers",
                "{%- if params.STAFF -%}staff link{%- endif -%}",
                "{% if variables.STAFF and variables.STAFF != empty and variables.STAFF != 0 %}staff link{% endif %}",
            ),
            # A tag inside a `{# #}` comment is part of the comment, so it can't close the condition early.
            (
                "tag_inside_a_comment",
                "{% if params.STAFF %}{# {% endif %} #}staff link{% endif %}",
                "{% if variables.STAFF and variables.STAFF != empty and variables.STAFF != 0 %}staff link{% endif %}",
            ),
            # Nothing inside a verbatim block is a tag, so a comment marker there can't swallow its closing tag.
            (
                "verbatim_ends_at_its_own_closing_tag",
                "{% verbatim %}{# x {% endverbatim %} #}{% if params.STAFF %}{% comment %}{% endverbatim %}"
                "{% endcomment %}staff{% endif %}",
                "{# x  #}{% if variables.STAFF and variables.STAFF != empty and variables.STAFF != 0 %}staff{% endif %}",
            ),
            (
                "contact_condition",
                '{% if contact.PLAN == "Pro" %}A{% elif contact.PLAN %}B{% else %}C{% endif %}',
                '{% if person.properties.PLAN == "Pro" %}A{% elsif person.properties.PLAN and '
                'person.properties.PLAN != empty and person.properties.PLAN != 0 and person.properties.PLAN != "false" '
                'and person.properties.PLAN != "0" %}B{% else %}C{% endif %}',
            ),
            # A person property can hold false as text, from the contacts step, or typed, from an SDK.
            (
                "boolean_attribute",
                "{% if not contact.OPT_IN %}no{% endif %}",
                "{% if person.properties.OPT_IN == nil or person.properties.OPT_IN == false or "
                "person.properties.OPT_IN == empty or person.properties.OPT_IN == 0 or "
                'person.properties.OPT_IN == "false" or person.properties.OPT_IN == "0" %}no{% endif %}',
            ),
            (
                "negated_condition",
                "{% if not params.COUPON %}none{% endif %}",
                "{% if variables.COUPON == nil or variables.COUPON == false or variables.COUPON == empty or "
                "variables.COUPON == 0 %}none{% endif %}",
            ),
            # Each shows as text, with its openings printed as text so Liquid still parses the rest.
            ("mirror_link", "{{ mirror }}", None),
            ("unknown_filter", "{{ contact.FIRSTNAME | title }}", None),
            ("stray_endif", "a {% endif %} b", None),
            # A delimiter inside a quoted argument belongs to the tag, so the inner value never prints.
            ("delimiters_in_a_quote", '{{ params.E | default:"{{ params.RESET }}" }}', None),
            ("stray_opening", "price {{ 5", None),
        ]
    )
    def test_converts_what_liquid_prints_the_same_way_and_keeps_the_rest_visible(
        self, _name: str, source: str, expected: str | None
    ) -> None:
        converted = convert_text(source)

        if expected is not None:
            assert converted.text == expected
            assert converted.unsupported == ()
        else:
            assert converted.unsupported
            assert "{{" not in converted.text.replace('{{ "{{" }}', "").replace('{{ "{%" }}', "")
            assert "{%" not in converted.text.replace('{{ "{%" }}', "")

    @parameterized.expand(
        [
            ("encryption_key", '{{ params.X | aes_256:"invented-key" }}', '{{ "{{" }} params.X | aes_256 }}'),
            ("comment", "a{% comment %}internal {{ params.T }}{% endcomment %}b", "ab"),
            ("verbatim", "{% verbatim %}{{ params.T }}{% endverbatim %}", '{{ "{{" }} params.T }}'),
        ]
    )
    def test_a_tag_shows_without_its_arguments_and_blocks_keep_their_rules(
        self, _name: str, source: str, expected: str
    ) -> None:
        converted = convert_text(source)

        assert converted.text == expected
        assert converted.params == ()

    def test_without_person_data_a_contact_condition_hides_its_section(self) -> None:
        converted = convert_text("{% if not contact.REVOKED %}link{% endif %}", transactional=True)

        assert converted.text == "{% if false %}link{% endif %}"

    def test_a_transactional_email_drops_the_unsubscribe_link_with_a_note(self) -> None:
        converted = convert_email("Subject", '<a href="{{ unsubscribe }}">Unsubscribe</a>', transactional=True)

        assert converted.html == '<a href="">Unsubscribe</a>'
        assert "PostHog removed Brevo's unsubscribe link" in " ".join(converted.notes)

    def test_notes_name_tags_without_the_templates_literals(self) -> None:
        converted = convert_email(
            "Subject",
            '{{ "secret-literal" | upper }}{% if params.C > "secret-code" %}x{% endif %}{{ params.K | aes_256:"secret" }}',
        )

        notes = " ".join(converted.notes)
        assert "secret" not in notes
        assert "{{ … }}" in notes and "{% if %}" in notes and "{{ params.K | aes_256 }}" in notes

    def test_html_comments_each_end_at_the_first_terminator(self) -> None:
        html = "<!-- a -->" * 3 + '<!-- b --!><img alt="{{ contact.N }}">'

        assert convert_email("Subject", html).html.endswith('<img alt="{{ person.properties.N }}">')

    def test_comment_openings_that_never_close_read_the_text_once(self) -> None:
        searches: list[int] = []
        real = brevo_templates._BLOCK_END

        class CountingPattern:
            def finditer(self, text: str) -> Any:
                searches.append(len(text))
                return real.finditer(text)

        with patch.object(brevo_templates, "_BLOCK_END", CountingPattern()):
            converted = convert_text("{% comment %}" * 300 + "{{ params.A }}")

        assert converted.text.endswith("{{ variables.A }}")
        assert len(searches) == 1

    def test_text_the_send_puts_into_html_as_it_is_keeps_safe_values_escaped(self) -> None:
        assert convert_text("{{ params.B | safe }}", allows_raw=False).text == "{{ variables.B }}"

    def test_a_template_with_too_many_tags_converts_none_of_them(self) -> None:
        with patch.object(brevo_templates, "MAX_TAGS", 3):
            converted = convert_email("Subject", "{{ params.A }} {{ params.B }} {{ params.C }} {{ params.D }}")

        assert (converted.html, converted.unconvertible) == ("", True)
        assert converted.notes[0].startswith("PostHog can't convert this email, because it has more than 3 Brevo tags")

    @parameterized.expand(
        [
            (
                "condition_longer_than_a_tag",
                "{% if " + " or ".join(f"params.GROUP_{n}" for n in range(60)) + " %}x{% endif %}",
            ),
            ("params_rebound", "{% set params = params.recipient %}{% if params.STAFF %}x{% endif %}"),
            ("comment_never_closes", "{% if params.STAFF %}x{% endif %} {# note"),
        ]
    )
    def test_tags_that_would_change_what_later_tags_mean_convert_nothing(self, _name: str, html: str) -> None:
        converted = convert_email("Subject", html)

        assert (converted.html, converted.unconvertible) == ("", True)

    @parameterized.expand(
        [
            (
                "number_comparison",
                "{% if contact.AGE == 3 %}adult {{ params.LINK }}{% else %}child{% endif %} end",
                '{% if false %}adult {{ variables.LINK }}{{ "{%" }} else %}child{% endif %} end',
                "{% if contact.AGE == 3 %}",
            ),
            (
                "unconvertible_elif",
                '{% if params.PLAN == "Pro" %}A{% elif params.AGE > 3 %}B{% endif %}',
                '{% if false %}A{{ "{%" }} elif params.AGE > 3 %}B{% endif %}',
                "{% elif params.AGE > 3 %}",
            ),
            ("unclosed", "a {% if params.X %}open", "a {% if false %}open{% endif %}", "{% if params.X %}"),
            (
                "inside_a_converted_condition",
                "{% if params.A %}{% if params.B == 1 %}x{% endif %}y{% endif %}",
                "{% if variables.A and variables.A != empty and variables.A != 0 %}{% if false %}x{% endif %}y"
                "{% endif %}",
                "{% if params.B == 1 %}",
            ),
            # Liquid reads `length` on any list, where Brevo looks for a field.
            (
                "length_lookup",
                "{% if params.approval.length %}x{% endif %}",
                "{% if false %}x{% endif %}",
                "{% if params.approval.length %}",
            ),
            ("tab_after_the_keyword", "{% if\tcontact.AGE == 3 %}x{% endif %}", "{% if false %}x{% endif %}", None),
            (
                "loop",
                "{% for x in params.items %}{{ x.name }}{% endfor %}",
                '{% if false %}{{ "{%" }} for x in params.items %}{{ "{{" }} x.name }}{{ "{%" }} endfor %}{% endif %}',
                "{% for x in params.items %}",
            ),
            # The loop's else belongs to the loop, so the outer condition keeps its guard.
            (
                "loop_else_inside_a_condition",
                "{% if params.A %}{% for x in params.L %}{{ x }}{% else %}staff{% endfor %}{% endif %}",
                '{% if variables.A and variables.A != empty and variables.A != 0 %}{% if false %}{{ "{%" }} for x in '
                'params.L %}{{ "{{" }} x }}{{ "{%" }} else %}staff{{ "{%" }} endfor %}{% endif %}{% endif %}',
                "{% for x in params.L %}",
            ),
            (
                "filter_block",
                "{% filter escape %}{{ params.T | safe }}{% endfilter %}",
                '{% if false %}{{ "{%" }} filter escape %}{{ "{{" }} params.T | safe }}{{ "{%" }} endfilter %}'
                "{% endif %}",
                "{% filter escape %}",
            ),
        ]
    )
    def test_a_condition_that_cant_convert_hides_its_whole_section(
        self, _name: str, source: str, expected: str, hidden: str | None
    ) -> None:
        converted = convert_text(source)
        hidden = hidden or source[: source.index("%}") + 2]

        assert converted.text == expected
        # A note names only the tag's keyword, never its comparison or literals.
        assert converted.hidden_conditions == ("{% " + hidden.removeprefix("{%").split()[0] + " %}",)

    @parameterized.expand(
        [
            ("quoted_attribute", '<a title="{{ contact.X }}">a</a>', '<a title="{{ person.properties.X }}">a</a>'),
            # Escaping keeps spaces, so a value in an unquoted attribute could add an attribute of its own.
            ("unquoted_attribute", "<a title={{ contact.X }}>a</a>", '<a title={{ "{{" }} contact.X }}>a</a>'),
            ("event_handler", '<a onclick="{{ params.X }}">a</a>', '<a onclick="{{ "{{" }} params.X }}">a</a>'),
            ("safe_param_in_attribute", '<a href="{{ params.U | safe }}">a</a>', '<a href="{{ variables.U }}">a</a>'),
            ("safe_param_in_text", "<p>{{ params.B | safe }}</p>", "<p>{{ variables.B | raw }}</p>"),
            # Unescaped HTML can leave an attribute open, so a value after it can't be placed.
            (
                "value_after_raw_html",
                '<p>{{ params.B | safe }}</p><a title="{{ contact.X }}">a</a>',
                '<p>{{ variables.B | raw }}</p><a title="{{ "{{" }} contact.X }}">a</a>',
            ),
            (
                "contact_attribute_as_a_ping_or_refresh",
                '<a ping="{{ contact.U }}">a</a><meta http-equiv="refresh" content="0;url={{ contact.U }}">',
                '<a ping="{{ "{{" }} contact.U }}">a</a><meta http-equiv="refresh" content="0;url={{ "{{" }} '
                'contact.U }}">',
            ),
            # A browser ends this comment at `--!>`, so the value after it sits in a URL attribute.
            (
                "comment_ended_the_way_a_browser_ends_it",
                '<!-- note --!><img alt="-->" src="{{ contact.URL }}">',
                '<!-- note --!><img alt="-->" src="{{ "{{" }} contact.URL }}">',
            ),
            (
                "contact_attribute_in_an_image_list",
                '<link rel="preload" imagesrcset="{{ contact.U }}"><img alt="{{ contact.NAME }}">',
                '<link rel="preload" imagesrcset="{{ "{{" }} contact.U }}"><img alt="{{ person.properties.NAME }}">',
            ),
            (
                "contact_attribute_as_a_link",
                '<a href="{{ contact.URL }}">a</a><a href="{{ params.URL }}">b</a>',
                '<a href="{{ "{{" }} contact.URL }}">a</a><a href="{{ variables.URL }}">b</a>',
            ),
            (
                "value_after_raw_html_and_another_filter",
                '<p>{{ params.B | safe | upper }}</p><a title="{{ contact.X }}">a</a>',
                '<p>{{ variables.B | raw | upcase }}</p><a title="{{ "{{" }} contact.X }}">a</a>',
            ),
            (
                "markup_in_an_argument",
                '<p>{{ params.T | default:"<img src=https://example.com/p?x=1&y=2>" }}</p>',
                '<p>{{ "{{" }} params.T | default }}</p>',
            ),
            # A hidden section prints neither quote, so the value after it would sit in an unquoted attribute.
            (
                "quote_inside_a_hidden_condition",
                '<a title={% if contact.AGE == 3 %}"q{% else %}"r{% endif %}{{ contact.X }}">a</a>',
                '<a title={% if false %}"q{{ "{%" }} else %}"r{% endif %}{{ "{{" }} contact.X }}">a</a>',
            ),
            (
                "script_end_inside_a_hidden_condition",
                "<script>{% if contact.AGE == 3 %}</script>a{% else %}</script>b{% endif %}{{ contact.X }}</script>",
                '<script>{% if false %}</script>a{{ "{%" }} else %}</script>b{% endif %}{{ "{{" }} contact.X }}'
                "</script>",
            ),
            # When the condition is false the quote isn't printed, so the value would sit in an unquoted attribute.
            (
                "quote_inside_a_condition",
                '<a title={% if params.A %}"{% endif %}{{ contact.X }}">a</a>',
                '<a title={% if variables.A and variables.A != empty and variables.A != 0 %}"{% endif %}'
                '{{ "{{" }} contact.X }}">a</a>',
            ),
        ]
    )
    def test_a_value_in_html_converts_only_where_liquid_escaping_keeps_it_in_place(
        self, _name: str, html: str, expected: str
    ) -> None:
        assert convert_email("Subject", html).html == expected

    def test_notes_name_each_tag_left_and_each_value_to_provide(self) -> None:
        converted = convert_email(
            "Hi {{ contact.PRENOM }}",
            "{{ params.ORDER_ID }} {{ mirror }} {{ update_profile }} {% if params.F %}x{% endif %}{{ contact.X }}"
            "{% if params.N == 1 %}y{% endif %}",
        )

        assert converted.notes == (
            "PostHog can't convert {{ mirror }}, so it shows as text. Replace it with Liquid or remove it.",
            "PostHog can't convert {% if %}, so it hid the section it controls. Rewrite it in Liquid to show the "
            "section again.",
            "PostHog converted the if conditions to Liquid. Send yourself a test to check each one.",
            "{{ update_profile }} now opens the PostHog preferences page.",
        )
        assert converted.send_notes == (
            "Set these person properties on your people or change the template: first_name (PRENOM in Brevo), X.",
            "Brevo fills F, ORDER_ID from the params your app sends. Send the same values as variables when you "
            "send this through PostHog.",
        )
