import { fireEvent, render } from '@testing-library/react'

import { EmailDocumentPreview } from './EmailDocumentPreview'

const ADA = { id: 'ada', displayName: 'Ada', properties: { first_name: 'Ada', plan: 'pro' } }
const GRACE = { id: 'grace', displayName: 'Grace', properties: { first_name: 'Grace', plan: 'free' } }
const HTML =
    '<p>{{ person.properties.first_name | upcase }}</p>{% if person.properties.plan == "pro" %}<p>Pro</p>{% else %}<p>Free</p>{% endif %}'

function previewText(html: string, liquid: boolean, person: typeof ADA | null): string {
    const { container } = render(
        <EmailDocumentPreview html={html} liquid={liquid} person={person} onPersonChange={() => {}} />
    )
    const srcDoc = container.querySelector('[data-attr="email-editor-preview-frame"]')?.getAttribute('srcdoc') ?? ''
    return new DOMParser().parseFromString(srcDoc, 'text/html').body.textContent ?? ''
}

describe('EmailDocumentPreview', () => {
    it.each([
        ['no one picked runs conditions without properties', true, null, 'Free'],
        ['a picked person fills filters and conditions', true, ADA, 'ADAPro'],
        ['an email that is not Liquid ignores the picked person', false, ADA, HTML.replace(/<[^>]+>/g, '')],
    ])('%s', (_, liquid, person, expected) => {
        expect(previewText(HTML, liquid, person)).toBe(expected)
    })

    it("loads images only for the email they were loaded for, since an image URL can carry a person's values", () => {
        const html = '<img src="https://images.example.com/p.png?name={{ person.properties.first_name }}">'
        const preview = (person: typeof ADA, email = html): JSX.Element => (
            <EmailDocumentPreview html={email} liquid person={person} onPersonChange={() => {}} />
        )
        const { container, rerender } = render(preview(ADA))
        const imagePolicy = (): string | undefined =>
            new DOMParser()
                .parseFromString(
                    container.querySelector('[data-attr="email-editor-preview-frame"]')?.getAttribute('srcdoc') ?? '',
                    'text/html'
                )
                .querySelector('meta[http-equiv="Content-Security-Policy"]')
                ?.getAttribute('content')
                ?.match(/img-src [^;]*/)?.[0]

        const blocked = imagePolicy()
        fireEvent.click(container.querySelector('[data-attr="email-editor-preview-load-images"]')!)
        const loaded = imagePolicy()
        rerender(preview({ ...ADA }))
        const samePersonAgain = imagePolicy()
        rerender(preview(ADA, `${html}<img src="https://images.example.com/plan.png?{{ person.properties.plan }}">`))
        const editedEmail = imagePolicy()
        fireEvent.click(container.querySelector('[data-attr="email-editor-preview-load-images"]')!)
        rerender(preview(GRACE, `${html}<img src="https://images.example.com/plan.png?{{ person.properties.plan }}">`))

        expect([blocked, loaded, samePersonAgain, editedEmail, imagePolicy()]).toEqual([
            'img-src data:',
            'img-src data: https:',
            'img-src data: https:',
            'img-src data:',
            'img-src data:',
        ])
    })
})
