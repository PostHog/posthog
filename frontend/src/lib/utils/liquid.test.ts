import { getTemplatingError } from 'products/workflows/frontend/Workflows/hogflows/steps/templatingError'

import { LiquidRenderer } from './liquid'

describe('LiquidRenderer', () => {
    const context = {
        person: { properties: { first_name: 'Ada', company: null } },
    }

    // Unlayer stores `>` as `&gt;`, so a renderer that skips the decode step compares the
    // literal entity and silently takes the wrong branch.
    it.each([
        ['on one line', '{% if person.properties.first_name != &quot;&quot; %}'],
        ['across lines', '{% if person.properties.first_name\n  != &quot;&quot; %}'],
        // The email editor saves a link's spaces as %20, inside the tag too.
        ['in a link', '{%%20if%20person.properties.first_name%20!=%20&quot;&quot;%20%}'],
    ])('renders a tag the editor has escaped %s', (_, openTag) => {
        const template = `${openTag}Hi {{ person.properties.first_name }}{% endif %}`
        expect(LiquidRenderer.render(template, context)).toBe('Hi Ada')
    })

    it.each([
        ['person.properties.first_name', true],
        ['person.properties.company', false],
        ['person.properties.missing', false],
        ['person.properties.first_name | upcase', true],
    ])('resolves(%s) is %s', (expression, expected) => {
        expect(LiquidRenderer.resolves(expression, context)).toBe(expected)
    })

    it.each([
        ['{{%20person.properties.company%20|%20default:%20&quot;a%20b&quot;%20}}', 'a%20b'],
        ['{{%20&quot;a\\&quot;b%20c&quot;%20|%20size%20}}', '7'],
    ])('keeps %%20 inside a quoted string, where it is part of the value: %s', (template, expected) => {
        expect(LiquidRenderer.render(template, context)).toBe(expected)
    })

    it('formats money with the currency filter, like the worker does at send time', () => {
        expect(
            LiquidRenderer.render('{{ amount | currency: "USD" }}', {
                amount: 1234.5,
            })
        ).toBe('$1,234.50')
    })

    it.each(['{% unsubscribe_url %}', '{%- unsubscribe_url -%}'])(
        'renders the Customer.io tag %s like the unsubscribe_url variable',
        (tag) => {
            const unsubscribe = {
                unsubscribe_url: 'https://example.com/preferences?token=abc&team=1',
            }
            expect(LiquidRenderer.render(`<a href="${tag}">x</a>`, unsubscribe)).toBe(
                LiquidRenderer.render('<a href="{{ unsubscribe_url }}">x</a>', unsubscribe)
            )
        }
    )

    it('treats an unparseable expression as unresolved rather than throwing', () => {
        expect(LiquidRenderer.resolves('person.properties[', context)).toBe(false)
    })

    it.each(['include', 'render', 'layout'])(
        'rejects both quoted and bare inherited prototype keys for %s with a fixed diagnostic',
        (tag) => {
            expect(() => LiquidRenderer.render(`{% ${tag} 'toString' %}`, context)).toThrow(
                `liquid tag ${tag} is not supported`
            )
            expect(() => LiquidRenderer.render(`{% ${tag} toString %}`, context)).toThrow(
                `liquid tag ${tag} is not supported`
            )
            expect(() => LiquidRenderer.render(`{% ${tag} constructor %}`, context)).toThrow(
                `liquid tag ${tag} is not supported`
            )
        }
    )

    it.each(['include', 'render', 'layout'])(
        'does not leak runtime variable values into %s errors for bare or embedded expressions',
        (tag) => {
            const marker = 'preview-field-value-4c3b2a'
            for (const target of ['dynamic_name', 'prefix-{{ dynamic_name }}', "'{{ dynamic_name }}'"]) {
                let errorMessage = ''
                try {
                    LiquidRenderer.render(`{% ${tag} ${target} %}`, {
                        ...context,
                        dynamic_name: marker,
                    })
                } catch (error) {
                    errorMessage = error instanceof Error ? error.message : String(error)
                }
                expect(errorMessage).toContain(`liquid tag ${tag} is not supported`)
                expect(errorMessage).not.toContain(marker)
            }
        }
    )

    it.each(['include', 'render', 'layout'])(
        'rejects unsupported %s during parse-only editor validation before render',
        (tag) => {
            expect(() => LiquidRenderer.parse(`{% ${tag} 'header' %}`)).toThrow(`liquid tag ${tag} is not supported`)
            expect(() => LiquidRenderer.parse(`{% ${tag} prefix-{{ unclosed %}`)).toThrow(
                `liquid tag ${tag} is not supported`
            )
        }
    )

    it.each(['{% layout none %}', '{%- layout  none -%}'])(
        'validates and renders the file-free %s form like a template without it',
        (tag) => {
            const template = `${tag}Hello {{ name }}`
            expect(getTemplatingError(template, 'liquid')).toBeUndefined()
            expect(LiquidRenderer.render(template, { name: 'Ada' })).toBe('Hello Ada')
        }
    )

    it.each(["{% layout 'base' %}", "{% include 'x' %}", "{% render 'x' %}", "{% layout 'none' %}"])(
        'still rejects the file-backed partial %s in editor validation',
        (tag) => {
            expect(getTemplatingError(`${tag}Hello {{ name }}`, 'liquid')).toMatch(/is not supported/)
        }
    )
})
