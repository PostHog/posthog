import { getSchema } from '@tiptap/core'
import type { NodeType } from '@tiptap/pm/model'
import { readFileSync } from 'fs'
import { join } from 'path'

import { nodeHtmlEnvironment } from '@posthog/email-document/nodeHtmlEnvironment'
import {
    EMAIL_DOCUMENT_CHILDREN,
    EMAIL_DOCUMENT_MARK_TYPES,
    EMAIL_DOCUMENT_NODE_TYPES,
    emailDocumentProblems,
    renderEmailDocument,
} from '@posthog/email-document/renderEmailDocument'

import { buildEmailExtensions } from './emailExtensions'

jest.mock('./components/EmailHtmlBlockView', () => ({ EmailHtmlBlockView: () => null }))
jest.mock('./components/EmailImageBlockView', () => ({ EmailImageBlockView: () => null }))
jest.mock('./components/EmailSocialBlockView', () => ({ EmailSocialBlockView: () => null }))
jest.mock('./components/EmailVariableChip', () => ({ EmailVariableChip: () => null }))

/** Every node type the schema lets this type hold, anywhere in its content. */
function allowedChildren(type: NodeType): string[] {
    const seen = new Set<string>()
    const pending = [type.contentMatch]
    const visited = new Set(pending)
    while (pending.length) {
        const match = pending.pop()!
        for (let index = 0; index < match.edgeCount; index++) {
            const edge = match.edge(index)
            seen.add(edge.type.name)
            if (!visited.has(edge.next)) {
                visited.add(edge.next)
                pending.push(edge.next)
            }
        }
    }
    return [...seen].sort()
}

describe('rendering an email document on the server', () => {
    const schema = getSchema(buildEmailExtensions(''))

    it('accepts exactly the blocks and marks the editor has', () => {
        expect([...EMAIL_DOCUMENT_NODE_TYPES].sort()).toEqual(Object.keys(schema.nodes).sort())
        expect([...EMAIL_DOCUMENT_MARK_TYPES].sort()).toEqual(Object.keys(schema.marks).sort())
    })

    it('nests blocks only where the editor allows them', () => {
        const children = Object.fromEntries(
            Object.values(schema.nodes).map((type) => [
                type.name,
                [...(EMAIL_DOCUMENT_CHILDREN[type.name] ?? [])].sort(),
            ])
        )
        const schemaChildren = Object.fromEntries(
            Object.values(schema.nodes).map((type) => [type.name, allowedChildren(type)])
        )
        expect(children).toEqual(schemaChildren)
    })

    // The expected values are what Chrome's DOMParser and a textarea give for the same input.
    it.each([
        [
            'named, numeric and legacy entities',
            'Tom &amp; Jerry &lt;3 &copy &#x1F600; &nbsp;&notin;',
            'Tom & Jerry <3 © 😀  ∉',
        ],
        ['line endings', 'a\r\nb\rc', 'a\nb\nc'],
        ['unknown and invalid references', '&amp;amp; &unknown; &#0; &#xD800;', '&amp; &unknown; � �'],
    ])('decodes %s as a browser does', (_, text, expected) => {
        expect(nodeHtmlEnvironment.decodeEntities(text)).toEqual(expected)
    })

    it.each([
        [
            'styles in head and body',
            '<!DOCTYPE html><html><head><style>p{color:red}</style></head><body><p>Hi</p><div><style>a{}</style><a href="{{ url }}">x</a></div></body></html>',
            {
                styles: '<style>p{color:red}</style><style>a{}</style>',
                body: '<p>Hi</p><div><a href="{{ url }}">x</a></div>',
            },
        ],
        [
            'unclosed tags',
            '<html><body><table><tr><td>cell<p>after</table>tail',
            { styles: '', body: '<table><tbody><tr><td>cell<p>after</p></td></tr></tbody></table>tail' },
        ],
        ['no body element', '<html><head><style>b{}</style></head></html>', { styles: '<style>b{}</style>', body: '' }],
        [
            'a style inside a template',
            '<html><body><template><style>t{}</style></template><p>keep</p></body></html>',
            { styles: '', body: '<template><style>t{}</style></template><p>keep</p>' },
        ],
    ])('splits a whole html document with %s as a browser does', (_, html, expected) => {
        expect(nodeHtmlEnvironment.splitHtmlDocument(html)).toEqual(expected)
    })

    it('renders the example in the designing-email-templates skill', () => {
        const reference = readFileSync(
            join(__dirname, '../../skills/designing-email-templates/references/email-document-json.md'),
            'utf8'
        )
        const examples = [...reference.matchAll(/```json\n([\s\S]*?)\n```/g)].map((match) => JSON.parse(match[1]))
        const doc = examples.find((example) => example.type === 'doc')

        expect(emailDocumentProblems(doc)).toEqual([])
        expect(renderEmailDocument(doc).html).toContain('Get started')
    })
})
