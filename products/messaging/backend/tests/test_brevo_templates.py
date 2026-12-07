from django.test import SimpleTestCase

from parameterized import parameterized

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
            ("param", '<a href="{{ params.URL }}">x</a>', '<a href="{{ variables.URL }}">x</a>'),
            ("nested_param", "{{ params.order.id }}", "{{ variables.order.id }}"),
            ("safe_param", "{{ params.BODY | safe }}", "{{ variables.BODY | raw }}"),
            # A person can set their own properties, so a value marked safe in Brevo is still escaped.
            ("safe_contact_attribute", "{{ contact.BIO | safe }}", "{{ person.properties.BIO }}"),
            ("unsubscribe", '<a href="{{ unsubscribe }}">u</a>', '<a href="{{ unsubscribe_url }}">u</a>'),
            (
                "condition",
                '{% if contact.PLAN == "Pro" %}A{% elif contact.PLAN %}B{% else %}C{% endif %}',
                '{% if person.properties.PLAN == "Pro" %}A{% elsif person.properties.PLAN and '
                'person.properties.PLAN != "" and person.properties.PLAN != 0 and person.properties.PLAN != "false" '
                'and person.properties.PLAN != "0" %}B{% else %}C{% endif %}',
            ),
            # A person property can hold false as text, from the contacts step, or typed, from an SDK.
            (
                "boolean_attribute",
                "{% if not contact.OPT_IN %}no{% endif %}",
                "{% if person.properties.OPT_IN == nil or person.properties.OPT_IN == false or "
                'person.properties.OPT_IN == "" or person.properties.OPT_IN == 0 or person.properties.OPT_IN == "false" '
                'or person.properties.OPT_IN == "0" %}no{% endif %}',
            ),
            (
                "negated_condition",
                "{% if not params.COUPON %}none{% endif %}",
                '{% if variables.COUPON == nil or variables.COUPON == false or variables.COUPON == "" or '
                "variables.COUPON == 0 %}none{% endif %}",
            ),
            # Each stays as written, with its openings printed as text so Liquid still parses the rest.
            ("loop", "{% for x in params.items %}{{ x.name }}{% endfor %}", None),
            ("mirror_link", "{{ mirror }}", None),
            ("unknown_filter", "{{ contact.FIRSTNAME | title }}", None),
            ("number_comparison", "{% if contact.AGE == 3 %}x{% endif %}", None),
            ("unclosed_condition", "{% if contact.X %}open", None),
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
            ("quoted_attribute", '<a title="{{ contact.X }}">a</a>', '<a title="{{ person.properties.X }}">a</a>'),
            # Escaping keeps spaces, so a value in an unquoted attribute could add an attribute of its own.
            ("unquoted_attribute", "<a title={{ contact.X }}>a</a>", '<a title={{ "{{" }} contact.X }}>a</a>'),
            ("event_handler", '<a onclick="{{ params.X }}">a</a>', '<a onclick="{{ "{{" }} params.X }}">a</a>'),
            ("safe_param_in_attribute", '<a href="{{ params.U | safe }}">a</a>', '<a href="{{ variables.U }}">a</a>'),
            ("safe_param_in_text", "<p>{{ params.B | safe }}</p>", "<p>{{ variables.B | raw }}</p>"),
        ]
    )
    def test_a_value_in_html_converts_only_where_liquid_escaping_keeps_it_in_place(
        self, _name: str, html: str, expected: str
    ) -> None:
        assert convert_email("Subject", html).html == expected

    def test_notes_name_each_tag_left_and_each_value_to_provide(self) -> None:
        converted = convert_email(
            "Hi {{ contact.PRENOM }}",
            "{{ params.ORDER_ID }} {{ mirror }} {{ update_profile }} {% if contact.X %}x{% endif %}",
        )

        assert converted.notes == (
            "PostHog can't convert {{ mirror }}, so it stays as written. Replace it with Liquid or remove it.",
            "PostHog converted the if conditions to Liquid. Send yourself a test to check each one.",
            "{{ update_profile }} now opens the PostHog preferences page.",
        )
        assert converted.send_notes == (
            "Set these person properties on your people or change the template: first_name (PRENOM in Brevo), X.",
            "Brevo fills ORDER_ID from the params your app sends. Send the same values as variables when you send "
            "this through PostHog.",
        )
