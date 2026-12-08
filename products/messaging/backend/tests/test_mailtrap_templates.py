import pytest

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
            ("invalid", "<p>{{#each items}}never closed</p>", "isn't valid Handlebars"),
            ("too_many_tags", "<p>{{a}}</p>" * 20_001, "too large to convert"),
            ("too_long", "<p>" + "x" * 1_000_001 + "{{a}}</p>", "too large to convert"),
        ]
    )
    def test_a_template_that_cant_convert_stays_as_text_and_says_so(self, _name: str, html: str, note: str) -> None:
        converted = convert_template({"subject": "s", "body_html": html})
        assert "{%" not in converted.html.replace('{{ "{{" }}', "")
        assert any(note in text for text in converted.notes)

    @parameterized.expand(
        [
            ("image", "body_html", '<img src="https://tracker.example/__unsubscribe_url__">'),
            ("srcset", "body_html", '<img srcset="__manage_subscriptions_url__ 2x">'),
            ("css", "body_html", '<div style="background:url(__unsubscribe_url__)">x</div>'),
            ("inside_another_url", "body_html", '<a href="https://tracker.example/?u=__unsubscribe_url__">x</a>'),
            ("link_text", "body_html", "<p>Go to __unsubscribe_url__</p>"),
            ("subject", "subject", "Leave at __unsubscribe_url__"),
            ("inside_a_text_url", "body_text", "https://tracker.example/__unsubscribe_url__"),
            (
                "anchor_inside_an_attribute",
                "body_html",
                '<img src="https://tracker.example/?x=<a href=__unsubscribe_url__/">',
            ),
            ("anchor_inside_a_comment", "body_html", '<!-- <a href="__unsubscribe_url__"> --><p>x</p>'),
            (
                "joins_braces",
                "body_html",
                '<img src="https://tracker.example/{__unsubscribe_url__{ person.properties.email }}">',
            ),
            (
                "comment_hides_the_attribute_end",
                "body_html",
                """<img src="https://tracker.example/p?data={{! " > }}<a title='>' href='__unsubscribe_url__'>">""",
            ),
            (
                "braces_joined_by_trimmed_comments",
                "body_text",
                "{ {{~!c~}} __unsubscribe_url__ {{~!c~}} { person.id }}",
            ),
            (
                "text_merged_by_a_trimmed_comment",
                "body_text",
                "Visit https://t.example/{{~! hi ~}} __unsubscribe_url__ now",
            ),
            (
                "text_after_a_condition",
                "body_text",
                "Visit https://t.example/{{#if x}}y{{/if~}} __unsubscribe_url__ now",
            ),
            (
                "after_a_condition",
                "body_html",
                '<img src="https://tracker.example/?{{#if x}}"{{/if}}><a href="__unsubscribe_url__">x</a>',
            ),
        ]
    )
    def test_an_unsubscribe_link_that_isnt_a_whole_link_is_removed(self, _name: str, field: str, source: str) -> None:
        template = {"subject": "s", "body_html": "<p>x</p>", "body_text": "x", field: source}

        converted = convert_template(template)

        # Anywhere else, the person's preferences link would reach another site.
        for text in (converted.subject, converted.html, converted.text):
            assert "unsubscribe_url" not in text and "manage_subscriptions_url" not in text
            # Removing the placeholder must not turn the text around it into Liquid that reads PostHog data.
            assert "{{ person" not in text
        assert any("removed Mailtrap's unsubscribe link" in note for note in converted.notes)

    @parameterized.expand(
        [
            ("unsubscribe", "__unsubscribe_url__", "{{ unsubscribe_url }}", "unsubscribe link now opens"),
            ("manage", "__manage_subscriptions_url__", "{{ unsubscribe_url }}", "subscription topics don't carry"),
            ("unknown", "__view_online_url__", "__view_online_url__", "doesn't fill __view_online_url__"),
        ]
    )
    def test_mailtrap_links(self, _name: str, link: str, expected: str, note: str) -> None:
        converted = convert_template(
            {"subject": "s", "body_html": f'<a href="{link}">x</a> {{{{{link}}}}}', "body_text": f"Leave: {link}"}
        )
        assert f'<a href="{expected}">x</a>' in converted.html
        # A value the app passes under the same name stays the app's.
        assert f"variables.{link}" in converted.html
        assert converted.text == f"Leave: {expected}"
        assert any(note in text for text in converted.notes)

    @pytest.mark.timeout(30, func_only=True)
    def test_link_placement_is_checked_in_linear_time(self) -> None:
        whitespace = convert_template(
            {"subject": "s", "body_html": "<a href=" + " " * 300_000 + "__unsubscribe_url__>"}
        )
        repeated_tags = convert_template(
            {"subject": "s", "body_html": "<!--" + "<a " * 300_000 + "--><a href=__unsubscribe_url__>x</a>"}
        )

        open_tags = convert_template({"subject": "s", "body_html": "<a " * 300_000 + "__unsubscribe_url__"})

        assert whitespace.html.endswith("{{ unsubscribe_url }}>")
        assert repeated_tags.html.endswith("<a href={{ unsubscribe_url }}>x</a>")
        assert "unsubscribe_url" not in open_tags.html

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
        ]
    )
    def test_notes_name_a_tag_that_didnt_convert_without_its_arguments(self, _name: str, html: str, kind: str) -> None:
        converted = convert_template({"subject": "s", "body_html": html})

        # Notes reach the run's results and the template's description, and a tag's arguments can hold private values.
        notes = " ".join(converted.notes)
        assert "sk_live_SECRET123" not in notes and "sk_live_SECRET123" not in " ".join(converted.unconverted_blocks)
        assert kind in notes

    def test_triple_braces_print_html_unescaped(self) -> None:
        converted = convert_template({"subject": "s", "body_html": "<div>{{{footer_html}}}</div>"})
        assert "| raw" in converted.html
