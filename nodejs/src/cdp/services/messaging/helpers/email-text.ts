import { compile } from 'html-to-text'

const MAX_HTML_CHARACTERS = 1 << 18

const HEADINGS = ['h1', 'h2', 'h3', 'h4', 'h5', 'h6']
const UNKNOWN_BLOCKS = ['center', 'dl', 'dt', 'dd', 'figure', 'figcaption', 'address', 'details', 'summary', 'fieldset']

const toText = compile({
    wordwrap: false,
    whitespaceCharacters: ' \t\r\n\f',
    selectors: [
        { selector: 'img', format: 'skip' },
        { selector: '[hidden]', format: 'skip' },
        { selector: '[style*="display:none" i]', format: 'skip' },
        { selector: '[style*="display: none" i]', format: 'skip' },
        ...HEADINGS.map((selector) => ({ selector, options: { uppercase: false } })),
        ...UNKNOWN_BLOCKS.map((selector) => ({ selector, format: 'block' })),
        { selector: 'hr', options: { length: 3 } },
        ...['blockquote', 'ul', 'ol'].map((selector) => ({ selector, format: 'block' })),
        { selector: 'li', format: 'block', options: { leadingLineBreaks: 1, trailingLineBreaks: 1 } },
        { selector: 'a', options: { hideLinkHrefIfSameAsText: true, linkBrackets: ['(', ')'] } },
        { selector: 'tr', format: 'block' },
        { selector: 'td', format: 'block', options: { leadingLineBreaks: 1, trailingLineBreaks: 1 } },
        { selector: 'th', format: 'block', options: { leadingLineBreaks: 1, trailingLineBreaks: 1 } },
    ],
})

export const plainTextFromHtml = (html: string): string => {
    if (html.length > MAX_HTML_CHARACTERS) {
        return ''
    }
    try {
        const text = toText(html).trim()
        return text.length <= html.length ? text : ''
    } catch {
        return ''
    }
}
