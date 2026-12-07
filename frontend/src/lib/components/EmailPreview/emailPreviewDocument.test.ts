import { emailPreviewDocument } from './emailPreviewDocument'

const PIXEL = '<img src="https://attacker.example/pixel.gif">'

function preview(html: string, loadRemote = false): Document {
    return new DOMParser().parseFromString(emailPreviewDocument(html, { loadRemote }), 'text/html')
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
    ])('puts the blocking policy first in the real head for %s', (_name, html) => {
        const doc = preview(html)

        expect(policyOf(doc)).toContain('img-src data:;')
        expect(doc.head.querySelector('base')?.getAttribute('target')).toBe('_blank')
    })

    it('loads only images once a person asks', () => {
        const policy = policyOf(preview(PIXEL, true)) ?? ''

        expect(policy).toContain('img-src data: https:;')
        expect(policy).toContain("style-src 'unsafe-inline';")
        expect(policy).toContain('font-src data:;')
    })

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
