import { emailPreviewDocument } from './emailPreviewDocument'

const PIXEL = '<img src="https://attacker.example/pixel.gif">'

function preview(html: string): Document {
    return new DOMParser().parseFromString(emailPreviewDocument(html), 'text/html')
}

function policyOf(doc: Document): string | null | undefined {
    return doc.head.firstElementChild?.matches('meta[http-equiv="Content-Security-Policy"]')
        ? doc.head.firstElementChild.getAttribute('content')
        : undefined
}

describe('emailPreviewDocument', () => {
    it.each([
        ['a full document', `<!DOCTYPE html><html><head><title>Hi</title></head><body>${PIXEL}</body></html>`],
        ['a fragment', `<p>Hi</p>${PIXEL}`],
        ['a head inside a comment', `<!-- <head> --><p>Hi</p>${PIXEL}`],
        ['a comment closed as soon as it opens', `<!--><img src="https://attacker.example/a.gif">-->`],
        ['a no-break space before the doctype', ` <!DOCTYPE html>${PIXEL}`],
        ['a byte order mark', `﻿${PIXEL}`],
        ['a comment before the doctype', `<!-- x --><!DOCTYPE html>${PIXEL}`],
        ['a head inside a quoted attribute', `<head data-note="> ${PIXEL.replace(/"/g, "'")}"><body>${PIXEL}</body>`],
        ['svg and math markup', `<svg><style>${PIXEL}</style></svg><math><mtext><table><mglyph><style>${PIXEL}`],
        ['a declarative shadow root', `<div><template shadowrootmode="open">${PIXEL}</template></div>`],
        ['a looser policy of its own', `<meta http-equiv="Content-Security-Policy" content="img-src *">${PIXEL}`],
    ])('puts the policy first in the real head, with images loading, for %s', (_name, html) => {
        const doc = preview(html)

        expect(policyOf(doc)).toContain('img-src data: https:;')
        expect(doc.head.querySelector('base')?.getAttribute('target')).toBe('_blank')
    })

    it.each([
        ['a refresh', '<meta http-equiv="Refresh" content="0;url=https://attacker.example/">'],
        ['a preconnect hint', '<link rel="preconnect" href="https://attacker.example">'],
        ['a dns prefetch hint', '<link rel="DNS-Prefetch" href="//attacker.example">'],
        ['a prefetch', '<link rel="prefetch" href="https://attacker.example/p">'],
        [
            'a referrer policy of its own',
            '<meta name="Referrer" content="unsafe-url"><a href="https://attacker.example/r">x</a>',
        ],
        ['a hint in a template', '<template><link rel="preconnect" href="https://attacker.example"></template>'],
        [
            'a refresh that only becomes a tag when the frame parses the output again',
            '<form><math><mtext></form><form><mglyph><style></math><meta http-equiv="refresh" content="0;url=https://attacker.example/">',
        ],
        [
            'a refresh in a declarative shadow root',
            '<div><template shadowrootmode="open"><meta http-equiv="refresh" content="0;url=https://attacker.example/"></template></div>',
        ],
    ])('drops %s, which no policy directive covers', (_name, tag) => {
        const output = emailPreviewDocument(`<html><head>${tag}</head><body><p>Hi</p>${tag}</body></html>`)

        expect(output.match(/attacker\.example/g) ?? []).toHaveLength(tag.includes('<a ') ? 2 : 0)
        expect(preview(tag).querySelectorAll('meta[name="referrer" i]')).toHaveLength(1)
    })

    it.each([
        ['quoted', '<meta name="referrer" content="unsafe-url">'],
        ['unquoted, after its content', '<META content=unsafe-url name=Referrer>'],
        ['with a closing bracket in a value', '<meta content="a>b" name="referrer">'],
        ['after a tag whose attribute name holds a quote', '<meta a"b><meta name="referrer" content="unsafe-url">'],
        ['with a space around its equals sign', '<meta content = "a>b" name = referrer>'],
    ])('removes a %s referrer policy before the dashboard parses the email', (_name, tag) => {
        const parse = jest.spyOn(DOMParser.prototype, 'parseFromString')
        try {
            emailPreviewDocument(`<html><head>${tag}</head><body><p>Hi</p></body></html>`)

            expect(parse.mock.calls.map(([markup]) => markup).join('')).not.toMatch(/referrer/i)
        } finally {
            parse.mockRestore()
        }
    })

    it.each([['_self'], ['_top'], ['_parent'], ['']])(
        'opens a link with target %p in a tab the sandbox refuses',
        (target) => {
            const doc = preview(
                `<a target="${target}" href="https://example.com/a">a</a><map><area target="${target}" href="https://example.com/b"></map>`
            )

            expect(Array.from(doc.querySelectorAll('a, area')).map((link) => link.getAttribute('target'))).toEqual([
                '_blank',
                '_blank',
            ])
        }
    )

    it.each([
        [
            'the XHTML transitional doctype emails use',
            '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Transitional//EN" "http://www.w3.org/TR/xhtml1/DTD/xhtml1-transitional.dtd"><html><body><p>Hi</p></body></html>',
            'CSS1Compat',
        ],
        ['a doctype after a blank line', '\n\n<!doctype html><p>Hi</p>', 'CSS1Compat'],
        ['no doctype', '<p>Hi</p>', 'BackCompat'],
    ])('keeps the rendering mode of %s', (_name, html, mode) => {
        expect(new DOMParser().parseFromString(html, 'text/html').compatMode).toBe(mode)
        expect(preview(html).compatMode).toBe(mode)
        expect(preview(html).body.textContent).toBe('Hi')
    })
})
