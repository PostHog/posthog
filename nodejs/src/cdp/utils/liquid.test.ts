import * as fs from 'fs'
import * as path from 'path'
import { register } from 'prom-client'

import { parseJSON } from '../../common/utils/json-parse'
import { HogFunctionInvocationGlobalsWithInputs } from '../types'
import {
    LiquidCheckBudget,
    LiquidCheckBudgetExceeded,
    LiquidRenderBudget,
    LiquidRenderer,
    findLiquidTemplateError,
} from './liquid'

type PostmarkRenderCase = {
    name: string
    part: 'html' | 'subject' | 'text'
    liquid: string
    model: Record<string, unknown>
    expected: string
    posthog_renders?: string
}

// Expected outputs come from Mustachio 2.1, and test_postmark_import.py pins the converter's `liquid` to this file.
const POSTMARK_RENDER_CASES: PostmarkRenderCase[] = parseJSON(
    fs.readFileSync(
        path.join(__dirname, '../../../../products/messaging/backend/tests/fixtures/postmark_render_cases.json'),
        'utf8'
    )
)

// .NET and LiquidJS write the same character with different HTML entities. Escaped characters stay escaped, so an
// escaped quote or tag never equals a raw one.
const ESCAPED_CHARACTERS: Record<string, string> = {
    '<': '&lt;',
    '>': '&gt;',
    '&': '&amp;',
    '"': '&quot;',
    "'": '&#39;',
}
const NAMED_ENTITIES: Record<string, string> = { quot: '"', apos: "'", lt: '<', gt: '>', amp: '&' }
const decodeEntityForms = (html: string): string =>
    html.replace(/&(#x[0-9a-f]+|#\d+|quot|apos|lt|gt|amp);/gi, (_, entity: string) => {
        const lower = entity.toLowerCase()
        const character = lower.startsWith('#x')
            ? String.fromCodePoint(parseInt(lower.slice(2), 16))
            : lower.startsWith('#')
              ? String.fromCodePoint(Number(lower.slice(1)))
              : NAMED_ENTITIES[lower]
        return ESCAPED_CHARACTERS[character] ?? character
    })

describe('LiquidRenderer', () => {
    let globals: HogFunctionInvocationGlobalsWithInputs

    beforeEach(() => {
        const fixedTime = new Date('2025-06-01T00:00:00Z')
        jest.spyOn(Date, 'now').mockReturnValue(fixedTime.getTime())

        globals = {
            event: {
                uuid: 'test-uuid',
                event: 'test_event',
                distinct_id: 'test-id',
                properties: {},
                elements_chain: '',
                timestamp: '2024-03-20T00:00:00Z',
                url: 'https://test.com',
            },
            person: {
                id: 'test-id',
                properties: {
                    email: 'test_person@example.com',
                },
                name: 'test_person',
                url: 'https://test.com',
            },
            groups: {
                'test-group': {
                    id: 'test-group-id',
                    type: 'test-group-type',
                    index: 0,
                    url: 'https://test.com',
                    properties: {},
                },
            },
            project: {
                id: 1,
                name: 'test-project',
                url: 'https://test.com',
            },
            source: {
                name: 'test-source',
                url: 'https://test.com',
            },
            inputs: {},
        }
    })

    describe('templates imported from SendGrid', () => {
        // Each `expected` is what Handlebars printed for `source`, and Python writes `liquid`, so this proves they agree.
        const renders: { name: string; liquid: string; data: object; expected: string; text?: boolean }[] = parseJSON(
            fs.readFileSync(
                path.join(
                    __dirname,
                    '../../../../products/messaging/backend/tests/fixtures/sendgrid_template_renders.json'
                ),
                'utf8'
            )
        )
        // Engines spell entities differently. Escaped characters stay escaped, so an escaped quote never equals a raw one.
        const escapedCharacters: Record<string, string> = {
            '<': '&lt;',
            '>': '&gt;',
            '&': '&amp;',
            '"': '&quot;',
            "'": '&#39;',
            '=': '&#x3D;',
            '`': '&#x60;',
        }
        const namedEntities: Record<string, string> = { quot: '"', apos: "'", lt: '<', gt: '>', amp: '&' }
        const sameCharacters = (html: string): string =>
            html.replace(/&(#x[0-9a-f]+|#\d+|quot|apos|lt|gt|amp);/gi, (_, entity: string) => {
                const lower = entity.toLowerCase()
                const character = lower.startsWith('#x')
                    ? String.fromCodePoint(parseInt(lower.slice(2), 16))
                    : lower.startsWith('#')
                      ? String.fromCodePoint(Number(lower.slice(1)))
                      : namedEntities[lower]
                return escapedCharacters[character] ?? character
            })

        it.each(renders)('$name', ({ liquid, data, expected, text }) => {
            const result = LiquidRenderer.renderWithHogFunctionGlobals(
                liquid,
                { ...globals, variables: data } as HogFunctionInvocationGlobalsWithInputs,
                new LiquidRenderBudget(),
                { escapeHtml: !text }
            )
            expect(sameCharacters(result)).toEqual(sameCharacters(expected))
        })
    })

    describe('findLiquidTemplateError', () => {
        it.each([
            ['a string', '{{ event.event', 'Liquid template error: output "{{ event.event" not closed'],
            [
                'a nested dictionary value',
                { a: { b: '{% invalid %}' } },
                'Liquid template error at "a.b": tag "invalid" not found',
            ],
            ['an array item', { list: ['ok', '{% if x %}'] }, 'Liquid template error at "list[1]":'],
            ['a key that holds a dot', { 'a.b': { c: '{% if %}' } }, `Liquid template error at "['a.b'].c":`],
            [
                'an early leaf inside an array wider than the node budget',
                ['{% invalid %}', ...Array(100_005).fill(0)],
                'Liquid template error at "[0]": tag "invalid" not found',
            ],
            [
                'a template over the parse length limit',
                { body: `{{ x }}${'a'.repeat(5_000_001)}` },
                'parse length limit exceeded',
            ],
            ['an unclosed tag ahead of a large email body', `{{ person.name ${'a'.repeat(300_000)}`, 'not closed'],
            [
                'a malformed statement inside a liquid block on line 4',
                'line1\nline2\n{% liquid\n  (unfinished)\n%}',
                'line:4, col:3',
            ],
        ])('names the broken leaf in %s', (_name, value, expected) => {
            expect(findLiquidTemplateError(value)).toContain(expected)
        })

        it.each([
            ['valid templates at any depth', { a: { b: ['{{ event.event }}', '{% if person %}x{% endif %}'] } }],
            ['values that are not strings', { count: 3, flag: true, none: null, list: [1, null] }],
            ['tags the email editor encoded', '{{ event.properties[&quot;$current_url&quot;] }}'],
            [
                'a liquid block with non-breaking space, Mongolian vowel separator blank lines, and a closing trim marker up to the statement limit',
                `{% liquid\n${'assign x = 1\n'.repeat(9_999)}\u00A0\n\u180E\n-%}`,
            ],
            ['a raw block with literal braces beyond the tag limit', `{% raw %}${'{{x}}'.repeat(10_001)}{% endraw %}`],
            [
                'a commented-out liquid block with unfinished syntax',
                '{% comment %}{% liquid\n  (unfinished)\n%}{% endcomment %}',
            ],
            [
                'a raw block inside a liquid block containing literal liquid syntax',
                '{% liquid\nraw\nliquid (sample)\nendraw\n%}',
            ],
            [
                'a large email body whose bytes sit outside its Liquid tags',
                `<img src="data:image/png;base64,${'A'.repeat(1_500_000)}" />{{ person.name }}`,
            ],
        ])('accepts %s', (_name, value) => {
            expect(findLiquidTemplateError(value)).toBeUndefined()
        })

        it.each([
            ['more leaves than one request may walk', { list: Array(100_001).fill('a') }],
            [
                'an object wider than one request may walk',
                { wide: Object.fromEntries(Array.from({ length: 100_001 }, (_, i) => [`k${i}`, 1])) },
            ],
            ['more characters than one request may parse', { a: 'a'.repeat(3_000_000), b: 'b'.repeat(3_000_000) }],
            ['more tags than one request may parse', { body: '{{x}}'.repeat(10_001) }],
            [
                'more liquid statements than one request may parse',
                { body: `{% liquid\n${'assign x = 1\n'.repeat(10_001)}%}` },
            ],
            [
                'tags split across values over the request tag budget',
                { a: '{{x}}'.repeat(6_000), b: '{{x}}'.repeat(6_000) },
            ],
            ['a single output tag with too many expression tokens', { body: `{{ ${'a '.repeat(100_001)}}}` }],
            ['an output tag with an oversized quoted string literal', { body: `{{ "${'a'.repeat(250_000)}" }}` }],
            [
                'an output tag hiding a closer in quotes before many tokens',
                { body: `{{ "}}" ${'a '.repeat(100_001)}}}` },
            ],
            ['a single block tag over the tag content budget', { body: `{% assign x = ${'a '.repeat(100_001)}%}` }],
            [
                'active tags following an endraw tag with trailing arguments',
                { body: `{% raw %}{% endraw extra %}${'{{x}}'.repeat(10_001)}` },
            ],
            [
                'nested liquid statements on a single line beyond the tag limit',
                { body: `{% liquid\n${'liquid '.repeat(10_000)}echo x\n%}` },
            ],
            [
                'nested liquid statements whose rescanned arguments exceed the tag content budget',
                { body: `{% liquid\n${'liquid '.repeat(4)}echo '${'a'.repeat(70_000)}'\n%}` },
            ],
            [
                'include partial filename containing more tags than the request budget',
                { body: `{% include '${'{{a}}'.repeat(10_001)}' %}` },
            ],
            [
                'render partial filename containing more tags than the request budget',
                { body: `{% render '${'{{a}}'.repeat(10_001)}' %}` },
            ],
            [
                'layout partial filename containing more tags than the request budget',
                { body: `{% layout '${'{{a}}'.repeat(10_001)}' %}` },
            ],
            [
                'valid tags counted before a tokenizer error plus tags in another value',
                { a: `${'{{x}}'.repeat(6_000)}{{ unclosed`, b: '{{x}}'.repeat(5_000) },
            ],
            [
                'more unclosed tags across separate values than the request tag budget',
                Object.fromEntries(Array.from({ length: 10_001 }, (_, i) => [`k${i}`, '{{'])),
            ],
        ])('stops on %s across the values that share a budget', (_name, value) => {
            const budget = new LiquidCheckBudget()
            expect(() => Object.values(value).forEach((v) => findLiquidTemplateError(v, budget))).toThrow(
                LiquidCheckBudgetExceeded
            )
        })
    })

    describe('basic rendering', () => {
        it('renders simple variables', () => {
            const template = 'Hello {{ person.name }}!'
            const result = LiquidRenderer.renderWithHogFunctionGlobals(template, globals)
            expect(LiquidRenderer['_liquid']).toBeDefined()
            expect(result).toMatchInlineSnapshot(`"Hello test_person!"`)
        })
    })

    describe('warehouse row record alias', () => {
        it.each([
            ['$warehouse_view_row', 'row@example.com'],
            ['$warehouse_source_row', 'row@example.com'],
            ['test_event', ''],
        ])('renders {{ record.email }} for %s as "%s"', (eventName, expected) => {
            globals.event.event = eventName
            globals.event.properties = { email: 'row@example.com' }

            expect(LiquidRenderer.renderWithHogFunctionGlobals('{{ record.email }}', globals)).toBe(expected)
        })
    })

    describe('memoized initialisation', () => {
        it('only initialises once', () => {
            LiquidRenderer['_liquid'] = null
            LiquidRenderer.renderWithHogFunctionGlobals('Hello {{ person.name }}!', globals)
            expect(LiquidRenderer['_liquid']).toBeDefined()
        })
    })

    describe('custom filters', () => {
        it('handles default filter', () => {
            const template = '{{ value | default: "fallback" }}'
            const result = LiquidRenderer.renderWithHogFunctionGlobals(template, { ...globals })
            expect(result).toMatchInlineSnapshot(`"fallback"`)
        })

        it('handles date filter with %Y%m%d format', () => {
            const template = '{{ "2024-03-20" | date: "%Y%m%d" }}'
            const result = LiquidRenderer.renderWithHogFunctionGlobals(template, globals)
            expect(result).toMatchInlineSnapshot(`"20240320"`)
        })

        it('handles date filter with %B %-d, %Y at %l:%M %p format', () => {
            const template = '{{ "2024-03-20T15:30:00" | date: "%B %-d, %Y at %l:%M %p" }}'
            const result = LiquidRenderer.renderWithHogFunctionGlobals(template, globals)
            expect(result).toMatchInlineSnapshot(`"March 20, 2024 at  3:30 PM"`)
        })

        it('handles date filter with %l:%M %p format', () => {
            const template = '{{ "2024-03-20T15:30:00" | date: "%l:%M %p" }}'
            const result = LiquidRenderer.renderWithHogFunctionGlobals(template, globals)
            expect(result).toMatchInlineSnapshot(`" 3:30 PM"`)
        })

        it('handles "now" in date filter', () => {
            const template = '{{ "now" | date: "%Y%m%d" }}'
            const result = LiquidRenderer.renderWithHogFunctionGlobals(template, globals)
            expect(result).toMatch(/^\d{8}$/)
        })

        it.each([
            ['{{ 1234.5 | currency: "USD" }}', '$1,234.50'],
            ['{{ "500" | currency }}', '$500.00'],
            ['{{ -20 | currency: "USD" }}', '-$20.00'],
            ['{{ 1234.5 | currency: "EUR" }}', '€1,234.50'],
            ['{{ 1234.5 | currency: "en-GB" }}', '£1,234.50'],
            ['{{ 1234.5 | currency: "en", "EUR" }}', '€1,234.50'],
            ['{{ 1234.5 | currency: "de-DE" }}', '1.234,50 €'],
            ['{{ 10 | currency: "zz-QQ" }}', '10'],
            ['{{ 10 | currency: "qxy-QQ", "USD" }}', '10'],
            ['{{ 10 | currency: "en-us" }}', '$10.00'],
            ['{{ missing | default: "ERROR" | currency: "USD" }}', 'ERROR'],
            ['{{ missing | currency: "USD" }}', ''],
            ['{{ 10 | currency: "not-a-code" }}', '10'],
        ])('formats %s with the currency filter', (template, expected) => {
            expect(LiquidRenderer.renderWithHogFunctionGlobals(template, globals)).toBe(expected)
        })
    })

    describe('unsubscribe_url tag', () => {
        const url = 'https://example.com/preferences?token=abc&team=1'
        const escapedUrl = 'https://example.com/preferences?token=abc&amp;team=1'

        // Each tag row sits next to the variable row it has to match.
        it.each([
            ['<a href="{{ unsubscribe_url }}">x</a>', true, url, `<a href="${escapedUrl}">x</a>`],
            ['<a href="{% unsubscribe_url %}">x</a>', true, url, `<a href="${escapedUrl}">x</a>`],
            ['<a href=" {%- unsubscribe_url -%} ">x</a>', true, url, `<a href="${escapedUrl}">x</a>`],
            ['Unsubscribe: {{ unsubscribe_url }}', false, url, `Unsubscribe: ${url}`],
            ['Unsubscribe: {% unsubscribe_url %}', false, url, `Unsubscribe: ${url}`],
            ['<a href="{{ unsubscribe_url }}">x</a>', true, undefined, '<a href="">x</a>'],
            ['<a href="{% unsubscribe_url %}">x</a>', true, undefined, '<a href="">x</a>'],
        ])('renders %s with escapeHtml %s', (template, escapeHtml, unsubscribe_url, expected) => {
            const result = LiquidRenderer.renderWithHogFunctionGlobals(
                template,
                { ...globals, unsubscribe_url },
                undefined,
                { escapeHtml }
            )
            expect(result).toBe(expected)
        })
    })

    describe('HTML decoding', () => {
        it('decodes HTML entities', () => {
            const template = '{{ "&lt;div&gt;Hello &amp; World&lt;/div&gt;" }}'
            const result = LiquidRenderer.renderWithHogFunctionGlobals(template, globals)
            expect(result).toMatchInlineSnapshot(`"&lt;div&gt;Hello &amp; World&lt;/div&gt;"`)
        })

        it('renders liquid elements that have been encoded', () => {
            const template = '{% if 1 &lt; 2 %}hello!{% endif %}'
            const result = LiquidRenderer.renderWithHogFunctionGlobals(template, globals)
            expect(result).toMatchInlineSnapshot(`"hello!"`)
        })

        it.each([
            ['a link variable', '<a href="/?n={{%20person.name%20|%20url_encode%20}}">', '<a href="/?n=test_person">'],
            ['a quoted string', '{{%20person.missing%20|%20default:%20&quot;a%20b&quot;%20}}', 'a%20b'],
            ['a tag', '{%%20if%201%20&lt;%202%20%}yes{%%20endif%20%}', 'yes'],
            ['a quoted string with an escaped quote', '{{%20&quot;a\\&quot;b%20c&quot;%20|%20size%20}}', '7'],
        ])('reads spaces the email editor saved as %%20 in %s', (_, template, expected) => {
            expect(LiquidRenderer.renderWithHogFunctionGlobals(template, globals)).toBe(expected)
        })

        it('preserves $ in template', () => {
            const template = '{{ "$100" }}'
            const result = LiquidRenderer.renderWithHogFunctionGlobals(template, globals)
            expect(result).toMatchInlineSnapshot(`"$100"`)
        })

        it("decodes unlayer's encoded complex example 1", () => {
            const html = `
<div style="font-size: 14px; line-height: 140%; text-align: left; word-wrap: break-word;">
    <p style="line-height: 140%;">hey {{person.properties.email}}</p>
<p style="line-height: 140%;">{% assign event_date_raw = "2025-06-15 14:30:00" %}<br />{% assign event_date = event_date_raw | date: "%Y%m%d" %}</p>
<p style="line-height: 140%;">{% assign today = "now" | date: "%Y%m%d" %}</p>
<p style="line-height: 140%;">{% assign event_friendly = event_date_raw | date: "%B %-d, %Y at %l:%M %p" %}<br />{% if event_date &gt; today %}<br />The event is coming up on {{ event_friendly }}.<br />{% elsif event_date == today %}<br />The event is happening today at {{ event_friendly | date: "%l:%M %p" }}!<br />{% else %}<br />This event took place on {{ event_friendly }}.<br />{% endif %}</p>
  </div>`

            const result = LiquidRenderer.renderWithHogFunctionGlobals(html, globals)
            expect(result).toMatchInlineSnapshot(`
                "
                <div style="font-size: 14px; line-height: 140%; text-align: left; word-wrap: break-word;">
                    <p style="line-height: 140%;">hey test_person@example.com</p>
                <p style="line-height: 140%;"><br /></p>
                <p style="line-height: 140%;"></p>
                <p style="line-height: 140%;"><br /><br />The event is coming up on June 15, 2025 at  2:30 PM.<br /></p>
                  </div>"
            `)
        })

        it("decodes unlayer's encoded complex example 2", () => {
            const html = `
{% assign events_raw = "Launch Party|2025-06-15 18:00:00,Team Retreat|2025-05-28 09:00:00,Product Demo|2025-06-02 14:00:00" %}

{% assign events = events_raw | split: "," %}

{% assign today = "now" | date: "%Y%m%d" %}

<ul>
  
  {% for event in events %}
    {% assign parts       = event | split: "|" %}
    {% assign event_name  = parts[0] %}
    {% assign raw_date    = parts[1] %}
    {% assign event_ymd   = raw_date | date: "%Y%m%d" %}
    {% assign friendly_dt = raw_date | date: "%B %-d, %Y at %l:%M %p" %}
    <li>
      <strong>{{ event_name }}</strong> – 
      {% if event_ymd > today %}
        Scheduled on {{ friendly_dt }}
      {% elsif event_ymd == today %}
        Happening today at {{ raw_date | date: "%l:%M %p" }}
      {% else %}
        Occurred on {{ friendly_dt }}
      {% endif %}
    </li>
  {% endfor %}
</ul>`

            const result = LiquidRenderer.renderWithHogFunctionGlobals(html, globals)
            expect(result).toMatchInlineSnapshot(`
                "






                <ul>
                  
                  
                    
                    
                    
                    
                    
                    <li>
                      <strong>Launch Party</strong> – 
                      
                        Scheduled on June 15, 2025 at  6:00 PM
                      
                    </li>
                  
                    
                    
                    
                    
                    
                    <li>
                      <strong>Team Retreat</strong> – 
                      
                        Occurred on May 28, 2025 at  9:00 AM
                      
                    </li>
                  
                    
                    
                    
                    
                    
                    <li>
                      <strong>Product Demo</strong> – 
                      
                        Scheduled on June 2, 2025 at  2:00 PM
                      
                    </li>
                  
                </ul>"
            `)
        })
    })

    describe.each(['render', 'include', 'layout'])('file inclusion via the %s tag is disabled', (tag) => {
        it('does not disclose local files within the working directory', () => {
            // The partial must live under the worker's cwd: LiquidJS confines file lookups there.
            const fixtureName = `liquid-fs-fixture-${process.pid}.txt`
            const fixturePath = path.join(process.cwd(), fixtureName)
            const secret = 'TOP_SECRET_FILE_CONTENTS'
            fs.writeFileSync(fixturePath, secret)

            try {
                LiquidRenderer['_liquid'] = null
                const template = `{% ${tag} '${fixtureName}' %}`

                let result: string
                try {
                    result = LiquidRenderer.renderWithHogFunctionGlobals(template, globals)
                } catch {
                    // A thrown lookup error also means the file was not disclosed
                    result = ''
                }

                expect(result).not.toContain(secret)
            } finally {
                fs.unlinkSync(fixturePath)
                LiquidRenderer['_liquid'] = null
            }
        })

        it.each(['toString', 'constructor', 'valueOf'])(
            'rejects both quoted and bare inherited prototype key %s with a fixed diagnostic',
            (key) => {
                expect(() => LiquidRenderer.renderWithHogFunctionGlobals(`{% ${tag} '${key}' %}`, globals)).toThrow(
                    `liquid tag ${tag} is not supported`
                )
                expect(() => LiquidRenderer.renderWithHogFunctionGlobals(`{% ${tag} ${key} %}`, globals)).toThrow(
                    `liquid tag ${tag} is not supported`
                )
            }
        )

        it.each([
            ['bare identifier', 'dynamic_name'],
            ['embedded expression', 'prefix-{{ dynamic_name }}'],
            ['quoted embedded expression', "'{{ dynamic_name }}'"],
        ])('does not leak runtime values via %s in partial tag errors', (_kind, target) => {
            const marker = 'runtime-field-value-9f8e7d'
            const template = `{% ${tag} ${target} %}`
            let errorMessage = ''
            try {
                LiquidRenderer.renderWithHogFunctionGlobals(template, {
                    ...globals,
                    dynamic_name: marker,
                } as unknown as HogFunctionInvocationGlobalsWithInputs)
            } catch (error) {
                errorMessage = error instanceof Error ? error.message : String(error)
            }
            expect(errorMessage).toContain(`liquid tag ${tag} is not supported`)
            expect(errorMessage).not.toContain(marker)
        })
    })

    describe('resource limits', () => {
        it.each([
            [
                'exponential string growth',
                "{% assign s = 'aaaaaaaa' %}{% for i in (1..40) %}{% assign s = s | append: s %}{% endfor %}{{ s | size }}",
                'memory alloc limit exceeded',
            ],
            [
                'CPU-bound nested loop',
                '{% assign a = (1..100) %}{% for i in a %}{% for j in a %}{% for k in a %}{% for l in a %}{% endfor %}{% endfor %}{% endfor %}{% endfor %}',
                'template render limit exceeded',
            ],
            ['oversized template source', '{{ person.name }}'.padEnd(6_000_000, ' '), 'parse length limit exceeded'],
            [
                'literal output amplification',
                `{% for i in (1..1100) %}${'a'.repeat(10_000)}{% endfor %}`,
                'liquid output limit exceeded',
            ],
        ])('rejects a template with %s instead of blocking the process', (_name, template, expectedError) => {
            expect(() => LiquidRenderer.renderWithHogFunctionGlobals(template, globals)).toThrow(expectedError)
        })

        it('renders an email body whose size comes from an inlined image, not from tags', () => {
            // Real bodies reach megabytes because a logo is inlined as a base64 data URI. They carry a
            // handful of tags, so tightening the length caps toward the typical template breaks them.
            const inlinedImage = `<img src="data:image/png;base64,${'A'.repeat(1_500_000)}" />`
            const template = `<html>${inlinedImage}<p>Hello {{ person.name }}</p></html>`

            const result = LiquidRenderer.renderWithHogFunctionGlobals(template, globals)

            expect(result).toContain('Hello test_person')
            expect(result.length).toBeGreaterThan(1_500_000)
        })

        it('rejects expression filters, which the render deadline cannot interrupt', () => {
            const template = '{{ (1..3) | where_exp: "x", "x > 1" | size }}'
            expect(() => LiquidRenderer.renderWithHogFunctionGlobals(template, globals)).toThrow(
                'liquid filter where_exp is not supported'
            )
        })

        it('decodes many unmatched openers in linear time', () => {
            const template = '{{'.repeat(50_000)
            const start = performance.now()
            expect(() => LiquidRenderer.renderWithHogFunctionGlobals(template, globals)).toThrow('not closed')
            expect(performance.now() - start).toBeLessThan(1000)
        })

        it('shares one budget across renders when given one', () => {
            const budget = new LiquidRenderBudget()
            const template = `{% for i in (1..600) %}${'a'.repeat(10_000)}{% endfor %}`
            expect(LiquidRenderer.renderWithHogFunctionGlobals(template, globals, budget)).toHaveLength(6_000_000)
            expect(() => LiquidRenderer.renderWithHogFunctionGlobals(template, globals, budget)).toThrow(
                'liquid output limit exceeded'
            )
        })

        it('renders normally after a rejected template', () => {
            expect(() =>
                LiquidRenderer.renderWithHogFunctionGlobals('{{ person.name }}'.padEnd(6_000_000, ' '), globals)
            ).toThrow('parse length limit exceeded')
            expect(LiquidRenderer.renderWithHogFunctionGlobals('Hello {{ person.name }}!', globals)).toBe(
                'Hello test_person!'
            )
        })

        it('warns and counts over-budget tag counts without failing the render by default', async () => {
            const metricBefore = await register.getSingleMetric('cdp_liquid_render_check_budget_exceeded_total')?.get()
            const beforeWarn = metricBefore?.values.find((entry) => entry.labels.mode === 'warn')?.value ?? 0
            const template = '{{ person.name }}'.repeat(10_001)

            const rendered = LiquidRenderer.renderWithHogFunctionGlobals(template, globals)

            expect(rendered).toHaveLength('test_person'.length * 10_001)
            const metricAfter = await register.getSingleMetric('cdp_liquid_render_check_budget_exceeded_total')?.get()
            const afterWarn = metricAfter?.values.find((entry) => entry.labels.mode === 'warn')?.value ?? 0
            expect(afterWarn).toBe(beforeWarn + 1)
        })

        it('rejects over-budget tag counts when checkBudgetMode is enforce', async () => {
            const metricBefore = await register.getSingleMetric('cdp_liquid_render_check_budget_exceeded_total')?.get()
            const beforeEnforce = metricBefore?.values.find((entry) => entry.labels.mode === 'enforce')?.value ?? 0
            const template = '{{ person.name }}'.repeat(10_001)

            expect(() =>
                LiquidRenderer.renderWithHogFunctionGlobals(template, globals, new LiquidRenderBudget(), {
                    checkBudgetMode: 'enforce',
                })
            ).toThrow(LiquidCheckBudgetExceeded)

            const metricAfter = await register.getSingleMetric('cdp_liquid_render_check_budget_exceeded_total')?.get()
            const afterEnforce = metricAfter?.values.find((entry) => entry.labels.mode === 'enforce')?.value ?? 0
            expect(afterEnforce).toBe(beforeEnforce + 1)
        })

        it('shares tag check budget across renders in enforce mode', () => {
            const budget = new LiquidRenderBudget()
            const first = '{{x}}'.repeat(6_000)
            const second = '{{x}}'.repeat(5_000)

            expect(
                LiquidRenderer.renderWithHogFunctionGlobals(first, globals, budget, { checkBudgetMode: 'enforce' })
            ).toBe('')
            expect(() =>
                LiquidRenderer.renderWithHogFunctionGlobals(second, globals, budget, { checkBudgetMode: 'enforce' })
            ).toThrow(LiquidCheckBudgetExceeded)
        })

        it('honors CDP_LIQUID_RENDER_CHECK_BUDGET_MODE environment setting', () => {
            const previous = process.env.CDP_LIQUID_RENDER_CHECK_BUDGET_MODE
            process.env.CDP_LIQUID_RENDER_CHECK_BUDGET_MODE = 'enforce'
            try {
                expect(() => LiquidRenderer.renderWithHogFunctionGlobals('{{x}}'.repeat(10_001), globals)).toThrow(
                    LiquidCheckBudgetExceeded
                )
            } finally {
                if (previous === undefined) {
                    delete process.env.CDP_LIQUID_RENDER_CHECK_BUDGET_MODE
                } else {
                    process.env.CDP_LIQUID_RENDER_CHECK_BUDGET_MODE = previous
                }
            }
        })

        it('skips tag budget counting when checkBudgetMode is off', async () => {
            const metricBefore = await register.getSingleMetric('cdp_liquid_render_check_budget_exceeded_total')?.get()
            const beforeTotal = metricBefore?.values.reduce((sum, entry) => sum + entry.value, 0) ?? 0

            expect(
                LiquidRenderer.renderWithHogFunctionGlobals('{{x}}'.repeat(10_001), globals, undefined, {
                    checkBudgetMode: 'off',
                })
            ).toBe('')

            const metricAfter = await register.getSingleMetric('cdp_liquid_render_check_budget_exceeded_total')?.get()
            const afterTotal = metricAfter?.values.reduce((sum, entry) => sum + entry.value, 0) ?? 0
            expect(afterTotal).toBe(beforeTotal)
        })

        it('scans bare partial filenames without stopping enforce mode early on subsequent tags', () => {
            const template = `{% if false %}{% include header.liquid %}{% endif %}${'{{x}}'.repeat(10_001)}`
            expect(() =>
                LiquidRenderer.renderWithHogFunctionGlobals(template, globals, new LiquidRenderBudget(), {
                    checkBudgetMode: 'enforce',
                })
            ).toThrow(LiquidCheckBudgetExceeded)
        })

        it('rejects a render before parsing when an earlier public render exhausted the shared time budget', () => {
            const budget = new LiquidRenderBudget()
            let nowMs = 0
            const nowSpy = jest.spyOn(performance, 'now').mockImplementation(() => nowMs)
            const timedGlobals = {
                ...globals,
                person: {
                    ...globals.person,
                    get name() {
                        nowMs = 10_000
                        return 'slow_person'
                    },
                },
            } as typeof globals
            try {
                expect(
                    LiquidRenderer.renderWithHogFunctionGlobals('Hello {{ person.name }}', timedGlobals, budget, {
                        checkBudgetMode: 'off',
                    })
                ).toBe('Hello slow_person')
                expect(() =>
                    LiquidRenderer.renderWithHogFunctionGlobals('{% if %}', globals, budget, { checkBudgetMode: 'off' })
                ).toThrow('template render limit exceeded')
            } finally {
                nowSpy.mockRestore()
            }
        })

        it('preserves bare layout none with or without named arguments while rejecting invalid partial tags', () => {
            for (const tag of ['{% layout none %}', "{% layout none, title: 'Welcome' %}"]) {
                const tmpl = `${tag}Hello {{ person.name }}`
                expect(findLiquidTemplateError({ body: tmpl })).toBeUndefined()
                expect(
                    LiquidRenderer.renderWithHogFunctionGlobals(tmpl, globals, undefined, { checkBudgetMode: 'off' })
                ).toBe('Hello test_person')
            }
            expect(() => LiquidRenderer.parse('{% if true %}{% layout none %}Hello{% endif %}')).toThrow(/endif/)
            expect(() => LiquidRenderer.parse('{% include %}')).toThrow('illegal file path')
            expect(() => LiquidRenderer.parse('{% include : %}')).toThrow('illegal file path')
            expect(() => LiquidRenderer.parse('{% layout %}')).toThrow('illegal file path')
            expect(() => LiquidRenderer.renderWithHogFunctionGlobals("{% layout 'base' %}Hello", globals)).toThrow(
                'liquid tag layout is not supported'
            )
        })

        it('handles quoted delimiters in inactive partial filenames and named arguments', () => {
            for (const template of [
                `{% if false %}{% include 'header.liquid', note: 'type {{ name' %}{% endif %}ok`,
                `{% if false %}{% include prefix-{{ '}}' }}.liquid %}{% endif %}ok`,
                String.raw`{% if false %}{% include "partials/{{ 'header' | append: \".liquid\" }}" %}{% endif %}ok`,
                `{% liquid\n  if false\n    include 'header.liquid'\n  endif\n%}ok`,
                `{% layout none\u00a0, title: 'Welcome' %}ok`,
            ]) {
                expect(findLiquidTemplateError({ body: template })).toBeUndefined()
                expect(
                    LiquidRenderer.renderWithHogFunctionGlobals(template, globals, new LiquidRenderBudget(), {
                        checkBudgetMode: 'enforce',
                    })
                ).toBe('ok')
            }
        })

        it('keeps warn-mode tag scan isolated from shared render allowance, skips low-headroom calls, and counts incomplete scans', async () => {
            const { register } = await import('prom-client')
            const exceededMetric = await register
                .getSingleMetric('cdp_liquid_render_check_budget_exceeded_total')
                ?.get()
            expect(exceededMetric?.values.map((v) => v.labels.mode).sort()).toEqual(['enforce', 'warn'])

            const readIncomplete = async (): Promise<number> =>
                (await register.getSingleMetric('cdp_liquid_render_check_scan_incomplete_total')?.get())?.values.find(
                    (v) => v.labels.mode === 'warn'
                )?.value ?? 0

            const incompleteBefore = await readIncomplete()
            const largeHtml = `${'a'.repeat(140_000)}done`
            let nowMs = 0
            let jumpedInScan = false
            const nowSpy = jest.spyOn(performance, 'now').mockImplementation(() => {
                if (!jumpedInScan && new Error().stack?.includes('chargeTags')) {
                    jumpedInScan = true
                    nowMs = 2_000
                }
                return nowMs
            })
            try {
                const budget = new LiquidRenderBudget()
                expect(
                    LiquidRenderer.renderWithHogFunctionGlobals(largeHtml, globals, budget, {
                        checkBudgetMode: 'warn',
                    }).endsWith('done')
                ).toBe(true)
                expect(
                    LiquidRenderer.renderWithHogFunctionGlobals('second-{{ person.name }}', globals, budget, {
                        checkBudgetMode: 'warn',
                    })
                ).toBe('second-test_person')
            } finally {
                nowSpy.mockRestore()
            }

            expect((await readIncomplete()) - incompleteBefore).toBe(2)

            let tightNow = 0
            const tightSpy = jest.spyOn(performance, 'now').mockImplementation(() => tightNow)
            const tightGlobals = {
                ...globals,
                person: {
                    ...globals.person,
                    get name() {
                        tightNow = 480
                        return 'slow_person'
                    },
                },
            } as typeof globals
            const tightBudget = new LiquidRenderBudget()
            const tightBefore = await readIncomplete()
            try {
                expect(
                    LiquidRenderer.renderWithHogFunctionGlobals('{{ person.name }}', tightGlobals, tightBudget, {
                        checkBudgetMode: 'off',
                    })
                ).toBe('slow_person')
                expect(
                    LiquidRenderer.renderWithHogFunctionGlobals('hello', globals, tightBudget, {
                        checkBudgetMode: 'warn',
                    })
                ).toBe('hello')
            } finally {
                tightSpy.mockRestore()
            }
            expect((await readIncomplete()) - tightBefore).toBe(1)
        })

        it('rejects bare embedded expressions in partial filenames over the check budget', () => {
            expect(() => findLiquidTemplateError({ body: `{% include prefix-${'{{a}}'.repeat(10_001)} %}` })).toThrow(
                LiquidCheckBudgetExceeded
            )
        })
    })

    describe('templates imported from Postmark', () => {
        it.each(POSTMARK_RENDER_CASES.map((c) => [c.name, c] as const))('%s', (_name, c) => {
            const rendered = LiquidRenderer.renderWithHogFunctionGlobals(
                c.liquid,
                { variables: c.model } as unknown as HogFunctionInvocationGlobalsWithInputs,
                undefined,
                { escapeHtml: c.part === 'html' }
            )
            expect(decodeEntityForms(rendered)).toEqual(decodeEntityForms(c.posthog_renders ?? c.expected))
        })
    })

    describe('renderWithHogFunctionGlobals', () => {
        it('renders with hog function globals', () => {
            const template = 'Event: {{ event.event }}, Person: {{ person.name }}'
            const globals: HogFunctionInvocationGlobalsWithInputs = {
                event: {
                    uuid: 'test-uuid',
                    event: 'test_event',
                    distinct_id: 'test-id',
                    properties: {},
                    elements_chain: '',
                    timestamp: '2024-03-20T00:00:00Z',
                    url: 'https://test.com',
                },
                person: {
                    id: 'test-id',
                    properties: {},
                    name: 'test_person',
                    url: 'https://test.com',
                },
                groups: {
                    'test-group': {
                        id: 'test-group-id',
                        type: 'test-group-type',
                        index: 0,
                        url: 'https://test.com',
                        properties: {},
                    },
                },
                project: {
                    id: 1,
                    name: 'test-project',
                    url: 'https://test.com',
                },
                source: {
                    name: 'test-source',
                    url: 'https://test.com',
                },
                inputs: {},
            }
            const result = LiquidRenderer.renderWithHogFunctionGlobals(template, globals)
            expect(result).toMatchInlineSnapshot(`"Event: test_event, Person: test_person"`)
        })

        it('includes now in context', () => {
            const template = '{{ now | date: "%Y%m%d" }}'
            const globals: HogFunctionInvocationGlobalsWithInputs = {
                event: {
                    uuid: 'test-uuid',
                    event: 'test_event',
                    distinct_id: 'test-id',
                    properties: {},
                    elements_chain: '',
                    timestamp: '2024-03-20T00:00:00Z',
                    url: 'https://test.com',
                },
                person: {
                    id: 'test-id',
                    properties: {},
                    name: 'test_person',
                    url: 'https://test.com',
                },
                groups: {
                    'test-group': {
                        id: 'test-group-id',
                        type: 'test-group-type',
                        index: 0,
                        url: 'https://test.com',
                        properties: {},
                    },
                },
                project: {
                    id: 1,
                    name: 'test-project',
                    url: 'https://test.com',
                },
                source: {
                    name: 'test-source',
                    url: 'https://test.com',
                },
                inputs: {},
            }
            const result = LiquidRenderer.renderWithHogFunctionGlobals(template, globals)
            expect(result).toMatch(/^\d{8}$/)
        })
    })

    // Written from real Handlebars and Go html/template output, and pinned to the Python converter by test_mailgun_import.py.
    describe('templates imported from Mailgun', () => {
        const cases: {
            name: string
            liquid: string
            variables: Record<string, unknown>
            expected: string
            globals?: Record<string, unknown>
            collapse_whitespace?: boolean
        }[] = parseJSON(
            fs.readFileSync(
                path.join(
                    __dirname,
                    '../../../../products/messaging/backend/tests/fixtures/mailgun_template_renders.json'
                ),
                'utf8'
            )
        )
        // Engines spell entities differently. Keep markup characters escaped so escaped text never equals real tags.
        const markupEntities: Record<string, string> = {
            '<': '&lt;',
            '>': '&gt;',
            '&': '&amp;',
            '"': '&quot;',
            "'": '&#39;',
            '=': '&#x3D;',
            '`': '&#x60;',
        }
        const namedEntities: Record<string, string> = { quot: '"', apos: "'", lt: '<', gt: '>', amp: '&' }
        const decodeEntities = (text: string): string =>
            text.replace(/&(#x[0-9a-f]+|#\d+|quot|apos|lt|gt|amp);/gi, (_, entity: string) => {
                const lower = entity.toLowerCase()
                const character = lower.startsWith('#x')
                    ? String.fromCodePoint(parseInt(lower.slice(2), 16))
                    : lower.startsWith('#')
                      ? String.fromCodePoint(Number(lower.slice(1)))
                      : namedEntities[lower]
                return markupEntities[character] ?? character
            })

        it.each(cases.map((testCase) => [testCase.name, testCase] as const))('renders %s', (_name, testCase) => {
            const rendered = decodeEntities(
                LiquidRenderer.renderWithHogFunctionGlobals(testCase.liquid, {
                    ...globals,
                    variables: testCase.variables,
                    ...testCase.globals,
                } as HogFunctionInvocationGlobalsWithInputs)
            )
            const expected = decodeEntities(testCase.expected)
            if (testCase.collapse_whitespace) {
                expect(rendered.replace(/\s+/g, ' ')).toEqual(expected.replace(/\s+/g, ' '))
            } else {
                expect(rendered).toEqual(expected)
            }
        })
    })
})
