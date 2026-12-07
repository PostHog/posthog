from django.test import SimpleTestCase

from parameterized import parameterized

from products.messaging.backend.provider_imports.loops_templates import TOO_LARGE_NOTE, EmailKind, convert_email


class TestLmxToLiquid(SimpleTestCase):
    @parameterized.expand(
        [
            ("data variable", "<Paragraph>{data.code}</Paragraph>", "<p>{{ variables.code }}</p>"),
            ("editor data variable", "<Paragraph>{DATA_VARIABLE:code}</Paragraph>", "<p>{{ variables.code }}</p>"),
            (
                "contact property",
                "<Paragraph>{contact.firstName} {plan}</Paragraph>",
                "<p>{{ person.properties.first_name }} {{ person.properties.plan }}</p>",
            ),
            (
                "unsubscribe",
                '<Paragraph><Link href="{system.unsubscribe_link}">x</Link></Paragraph>',
                'href="{{ unsubscribe_url }}"',
            ),
            (
                "text is escaped",
                "<Paragraph>&lt;script&gt;alert(1)&lt;/script&gt;</Paragraph>",
                "<p>&lt;script&gt;alert(1)&lt;/script&gt;</p>",
            ),
            ("doubled braces stay text", "<Paragraph>{{ x }}</Paragraph>", "<p>&#123;&#123; x &#125;&#125;</p>"),
            (
                "braces split by a tag stay text",
                "<Paragraph>{<Mark>{</Mark> 7*7 }}</Paragraph>",
                "<p>&#123;&#123; 7*7 &#125;&#125;</p>",
            ),
            ("unsafe link is dropped", '<Paragraph><Link href="javascript:alert(1)">x</Link></Paragraph>', 'href="#"'),
            (
                "repeated block",
                '<For variable="{data.items}"><Paragraph>{data.items[].name}</Paragraph></For>',
                "{% for item_1 in variables.items limit: 100 %}<p>{{ item_1.name }}</p>{% endfor %}",
            ),
            (
                "section shown when the variable has a value",
                '<Section if="{data.vip}"><Paragraph>VIP</Paragraph></Section>',
                "{% if variables.vip != blank %}<div><p>VIP</p></div>{% endif %}",
            ),
            (
                "section compared as text",
                '<Section if="{contact.plan}" ifOperation="equal" ifValue="pro"><Paragraph>x</Paragraph></Section>',
                "{% capture condition_text_1 %}{{ person.properties.plan | raw }}{% endcapture %}"
                "{% if person.properties.plan != nil and condition_text_1 == 'pro' %}",
            ),
            (
                "section compared as a number",
                '<Section if="{contact.age}" ifOperation="greater_than" ifValue="17"><Paragraph>x</Paragraph></Section>',
                "{% if person.properties.age != nil and person.properties.age > 17 %}",
            ),
            (
                "section hidden when the text is in the variable",
                '<Section if="{contact.email}" ifOperation="not_contains" ifValue="example.com"><Paragraph>x</Paragraph>'
                "</Section>",
                "{% capture condition_text_1 %}{{ person.properties.email | raw }}{% endcapture %}"
                "{% if person.properties.email != nil %}{% unless condition_text_1 contains 'example.com' %}"
                "<div><p>x</p></div>{% endunless %}{% endif %}",
            ),
            (
                "saved component with its blocks",
                '<Component componentId="c1" paddingTop="16"><Paragraph>Hi {contact.firstName}</Paragraph></Component>',
                '<div style="padding-top:16px"><p>Hi {{ person.properties.first_name }}</p></div>',
            ),
            (
                "social icons",
                '<Icons align="center"><Icon name="square-x-twitter" href="https://example.com/x" />'
                '<Icon name="mastodon" href="https://example.com/m" /></Icons>',
                '<a href="https://example.com/x">X</a> | <a href="https://example.com/m">Mastodon</a>',
            ),
            (
                "loop inside a loop over the same list",
                '<For variable="{data.a}"><For variable="{data.a}"><Paragraph>{data.a[].n}</Paragraph></For></For>',
                "{% for item_2 in variables.a limit: 100 %}<p>{{ item_2.n }}</p>{% endfor %}",
            ),
            (
                "image with a per-recipient source",
                '<Image src="https://example.com/placeholder.png" dynamicSrc="{contact.avatar}" />',
                '<img src="{{ person.properties.avatar }}"',
            ),
            (
                "link Loops doesn't track",
                '<Paragraph><Link href="https://example.com/t" notrack="true">x</Link></Paragraph>',
                '<a href="https://example.com/t" data-ph-no-track>',
            ),
            (
                "button in a section Loops doesn't track",
                '<Section notrack="true"><Button href="https://example.com/t">x</Button></Section>',
                '<a href="https://example.com/t" data-ph-no-track style=',
            ),
            (
                "transactional link, which Loops never tracks",
                '<Paragraph><Link href="https://example.com/reset">x</Link></Paragraph>',
                '<a href="https://example.com/reset" data-ph-no-track>',
                "transactional",
            ),
            (
                "section with a condition that can't convert stays hidden",
                '<Section if="{contact.n}" ifOperation="greater_than" ifValue="two"><Paragraph>x</Paragraph></Section>',
                "{% if false %}<div><p>x</p></div>{% endif %}",
            ),
            (
                "transactional contact property comes from the send's variables",
                "<Paragraph>{contact.firstName}</Paragraph>",
                "<p>{{ variables.contact.firstName }}</p>",
                "transactional",
            ),
        ]
    )
    def test_lmx_becomes_html_with_liquid_variables(
        self, _name: str, lmx: str, expected: str, kind: EmailKind = "campaign"
    ) -> None:
        assert expected in convert_email({"lmx": lmx}, kind).html

    @parameterized.expand(
        [
            ("unknown variable", "<Paragraph>{EVENT_PROPERTY:x}</Paragraph>", "can't convert {EVENT_PROPERTY:x}"),
            ("component", '<Component componentId="c1" />', "saved components"),
            ("broken markup", "<Paragraph>unclosed", "couldn't read"),
            (
                "number condition with text",
                '<Section if="{contact.n}" ifOperation="greater_than" ifValue="two"><Paragraph>x</Paragraph></Section>',
                "hid them",
            ),
            ("fallback with a quote", "<Paragraph>{data.n}</Paragraph>", "can't keep"),
            ("fallback with a line break", '<Paragraph><Link href="{data.nl}">x</Link></Paragraph>', "can't keep"),
            (
                "unsafe fallback link",
                '<Paragraph><Link href="{data.u}">x</Link></Paragraph>',
                "removed the fallback for u",
            ),
            (
                "unsafe fallback after a safe one",
                '<Paragraph><Link href="{data.safe}{data.u}">x</Link></Paragraph>',
                "removed the fallback for u",
            ),
            (
                "unsafe scheme after a variable",
                '<Paragraph><Link href="{data.p}javascript:alert(1)">x</Link></Paragraph>',
                "Some links didn't start",
            ),
            ("image without a web address", '<Image src="data:image/png;base64,AAAA" />', "Some images didn't"),
            ("deep nesting", "<Section>" * 300 + "</Section>" * 300, "nested too deeply"),
            (
                "fallbacks that grow past the size cap",
                "<Paragraph>" + "{data.big}" * 5000 + "</Paragraph>",
                "too large",
            ),
            ("contact property", "<Paragraph>{contact.plan}</Paragraph>", "send's variables under contact"),
            ("no content", "", "no content in Loops"),
        ]
    )
    def test_what_does_not_carry_over_is_named_in_a_note(self, _name: str, lmx: str, note: str) -> None:
        fallbacks = {
            "n": "it's",
            "u": "javascript:alert(1)",
            "nl": "java\nscript:alert(1)",
            "safe": "https://example.com",
            "big": "a" * 1000,
        }
        converted = convert_email({"lmx": lmx, "dataVariablesFallbacks": fallbacks}, "transactional")

        assert any(note in text for text in converted.notes), converted.notes

    def test_a_subject_keeps_its_characters_and_the_preview_text_is_escaped(self) -> None:
        converted = convert_email(
            {
                "subject": "Tom & Jerry <3 {DATA_VARIABLE:name}",
                "previewText": "<img src=x onerror=alert(1)> {DATA_VARIABLE:name}",
                "dataVariablesFallbacks": {"name": "you"},
            },
            "transactional",
        )

        assert converted.subject == "Tom & Jerry <3 {{ variables.name | default: 'you' }}"
        assert converted.preview_text == "&lt;img src=x onerror=alert(1)&gt; {{ variables.name | default: 'you' }}"

    def test_a_body_too_large_to_convert_keeps_the_subject(self) -> None:
        converted = convert_email(
            {
                "subject": "Your receipt",
                "lmx": "<Paragraph>" + "{data.big}" * 5000 + "</Paragraph>",
                "dataVariablesFallbacks": {"big": "a" * 1000},
            },
            "transactional",
        )

        assert (converted.subject, converted.html) == ("Your receipt", "")
        assert TOO_LARGE_NOTE in converted.notes
