from django.test import SimpleTestCase

from parameterized import parameterized

from products.messaging.backend.provider_imports.mailtrap_templates import convert_template


class TestMailtrapTemplates(SimpleTestCase):
    @parameterized.expand(
        [
            ("value", "Hi {{name}}", 'Hi {{ variables.name | join: "," }}', ()),
            ("nested_value", "{{user.city}}", '{{ variables.user.city | join: "," }}', ()),
            (
                "helper_mailtrap_lacks",
                "{{formatDate when}}",
                "{% raw %}{{formatDate when}}{% endraw %}",
                ("formatDate",),
            ),
            ("unicode", "Olá {{nome}} 🎉", 'Olá {{ variables.nome | join: "," }} 🎉', ()),
        ]
    )
    def test_subject(self, _name: str, source: str, expected: str, flagged: tuple[str, ...]) -> None:
        converted = convert_template({"subject": source, "body_html": "<p>x</p>"})
        assert converted.subject == expected
        assert all(any(tag in note for note in converted.notes) for tag in flagged)
        assert any("can't convert" in note for note in converted.notes) == bool(flagged)

    @parameterized.expand(
        [
            ("invalid", "<p>{{#each items}}SECRET never closed</p>", "isn't valid Handlebars"),
            ("too_many_tags", "<p>{{#if ok}}SECRET{{/if}}</p>" + "<p>{{a}}</p>" * 20_001, "too large to convert"),
            ("too_long", "<p>{{#if ok}}SECRET{{/if}}" + "x" * 1_000_001 + "</p>", "too large to convert"),
            ("unconverted_condition", "<p>{{#if access.first}}SECRET{{/if}}</p>", "a `#if` block"),
        ]
    )
    def test_a_template_that_cant_convert_is_not_sendable(self, _name: str, html: str, note: str) -> None:
        converted = convert_template({"subject": "s", "body_html": html, "body_text": "SECRET"})

        # As written, every branch would reach every recipient, so nothing of the template is left to send.
        assert converted.skip_reason and note in converted.skip_reason
        assert "SECRET" not in converted.subject + converted.html + converted.text

    @parameterized.expand(
        [
            ("href", "body_html", '<a href="__unsubscribe_url__">Leave</a>'),
            ("unquoted_href_with_no_break_space", "body_html", "<a href=__unsubscribe_url__\u00a0>Leave</a>"),
            ("after_raw_html", "body_html", '{{{footer}}}<a href="__manage_subscriptions_url__">Manage</a>'),
            ("image", "body_html", '<img src="https://tracker.example/__unsubscribe_url__">'),
            ("plain_text", "body_text", "Leave: __unsubscribe_url__"),
            ("plain_text_in_parentheses", "body_text", "(__unsubscribe_url__)"),
            ("glued_to_a_word", "body_text", "Leave:x__unsubscribe_url__now"),
            ("subject", "subject", "Leave at __unsubscribe_url__"),
            ("joins_braces", "body_html", "{__unsubscribe_url__{ person.properties.email }}"),
            ("joins_triple_braces", "body_html", "{__unsubscribe_url__{{footer}}}"),
        ]
    )
    def test_unsubscribe_placeholders_are_removed_and_flagged(self, _name: str, field: str, source: str) -> None:
        converted = convert_template({"subject": "s", "body_html": "<p>x</p>", "body_text": "x", field: source})

        # No placeholder can become the person's preferences link, so none can reach another site.
        for text in (converted.subject, converted.html, converted.text):
            assert "_url__" not in text and "unsubscribe_url }}" not in text and "{{ person" not in text
            # Braces joined around a removed placeholder would turn an escaped value into raw HTML.
            assert "| raw" not in text or "{{{" in source
        assert any("Add PostHog's unsubscribe link" in note for note in converted.notes)

    def test_a_placeholder_posthog_doesnt_know_stays_and_is_named(self) -> None:
        converted = convert_template({"subject": "s", "body_html": '<a href="__view_online_url__">View</a>'})

        assert '<a href="__view_online_url__">' in converted.html
        assert any("doesn't fill __view_online_url__" in note for note in converted.notes)

    def test_an_empty_map_fails_a_condition_as_in_mailtrap(self) -> None:
        # Mailtrap's Handlebars treats an empty map as false, and Liquid's `empty` matches one.
        converted = convert_template(
            {"subject": "s", "body_html": "{{#if grants}}a{{/if}}{{#unless grants}}b{{/unless}}"}
        )

        assert converted.html == (
            "{% if variables.grants != nil and variables.grants != false and variables.grants != 0 and "
            "variables.grants != empty %}a{% endif %}"
            "{% if variables.grants == nil or variables.grants == false or variables.grants == 0 or "
            "variables.grants == empty %}b{% endif %}"
        )

    @parameterized.expand(
        [
            ("block", '{{#customHelper "sk_live_SECRET123"}}x{{/customHelper}}', "a `#customHelper` block"),
            ("helper", '{{formatDate when "sk_live_SECRET123"}}', "a `formatDate` helper"),
            ("chained_branch", '{{#if ok}}a{{else if a "sk_live_SECRET123"}}b{{/if}}', "an `else` branch"),
            ("literal_like_a_variable", '{{custom "variables.sk_live_SECRET123"}}', "a `custom` helper"),
        ]
    )
    def test_notes_name_a_tag_that_didnt_convert_without_its_arguments(self, _name: str, html: str, kind: str) -> None:
        converted = convert_template({"subject": "s", "body_html": html})

        # Notes reach the run's results and the template's description, and a tag's arguments can hold private values.
        notes = " ".join(converted.notes)
        assert "sk_live_SECRET123" not in notes and "sk_live_SECRET123" not in (converted.skip_reason or "")
        assert kind in notes

    def test_triple_braces_print_html_unescaped(self) -> None:
        converted = convert_template({"subject": "s", "body_html": "<div>{{{footer_html}}}</div>"})
        assert "| raw" in converted.html
