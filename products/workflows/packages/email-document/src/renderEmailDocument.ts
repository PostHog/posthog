import {
    EMAIL_DOCUMENT_DESIGN_KEY,
    EmailDocument,
    JSONContent,
    emailDocumentVersion,
    isEmailDocEmpty,
} from './emailDocument'
import { emailDocumentToUnlayer } from './emailDocumentToUnlayer'
import { htmlToEmailText } from './htmlToEmailText'
import { renderEmailHtml, renderEmailText, safeEmailDoc } from './renderEmailHtml'

/** The node types the editor's schema has. A document with any other type can't open in the editor. */
export const EMAIL_DOCUMENT_NODE_TYPES = [
    'blockquote',
    'bulletList',
    'doc',
    'emailButton',
    'emailColumn',
    'emailColumns',
    'emailHtml',
    'emailImage',
    'emailMenu',
    'emailSection',
    'emailSocial',
    'emailSpacer',
    'hardBreak',
    'heading',
    'horizontalRule',
    'listItem',
    'orderedList',
    'paragraph',
    'text',
    'variable',
] as const

/** The mark types the editor's schema has. */
export const EMAIL_DOCUMENT_MARK_TYPES = ['bold', 'code', 'italic', 'link', 'strike', 'textStyle', 'underline'] as const

const INLINE = ['text', 'hardBreak', 'variable']
const COLUMN_BLOCKS = [
    'paragraph',
    'heading',
    'bulletList',
    'orderedList',
    'blockquote',
    'horizontalRule',
    'emailImage',
    'emailButton',
    'emailSpacer',
    'emailHtml',
    'emailMenu',
    'emailSocial',
]
const BLOCKS = [...COLUMN_BLOCKS, 'emailColumns']

/** The node types each node may hold, as the editor's schema allows. A type left out holds nothing. */
export const EMAIL_DOCUMENT_CHILDREN: Record<string, readonly string[]> = {
    doc: [...BLOCKS, 'emailSection'],
    paragraph: INLINE,
    heading: INLINE,
    emailButton: INLINE,
    blockquote: BLOCKS,
    bulletList: ['listItem'],
    orderedList: ['listItem'],
    listItem: BLOCKS,
    emailColumns: ['emailColumn'],
    emailColumn: COLUMN_BLOCKS,
    emailSection: BLOCKS,
}

const NODE_TYPES = new Set<string>(EMAIL_DOCUMENT_NODE_TYPES)
const MARK_TYPES = new Set<string>(EMAIL_DOCUMENT_MARK_TYPES)
const MAX_PROBLEMS = 20

function isObject(value: unknown): value is Record<string, unknown> {
    return !!value && typeof value === 'object' && !Array.isArray(value)
}

/** Why a document written outside the editor can't be saved, such as by an agent. Empty when it can. */
export function emailDocumentProblems(doc: unknown): string[] {
    const problems: string[] = []
    const add = (problem: string): void => {
        if (problems.length < MAX_PROBLEMS) {
            problems.push(problem)
        }
    }
    if (!isObject(doc) || doc.type !== 'doc') {
        return ['The document must be an object with type "doc".']
    }
    if (!Array.isArray(doc.content) || doc.content.length === 0) {
        return ['The document needs at least one block in content.']
    }
    if (doc.attrs !== undefined && !isObject(doc.attrs)) {
        add('doc.attrs must be an object.')
    }
    const visit = (node: unknown, path: string, parent: string | null): void => {
        if (!isObject(node)) {
            add(`${path} must be an object.`)
            return
        }
        const type = node.type
        if (typeof type !== 'string' || !NODE_TYPES.has(type) || (type === 'doc') !== (parent === null)) {
            add(`${path} has type ${JSON.stringify(type)}, which isn't a block the editor has.`)
            return
        }
        if (parent !== null && !(EMAIL_DOCUMENT_CHILDREN[parent] ?? []).includes(type)) {
            add(`${path} is a ${type}, which can't go inside a ${parent}.`)
        }
        if (type === 'text' && (typeof node.text !== 'string' || node.text === '')) {
            add(`${path} is a text node without text.`)
        }
        if (node.attrs !== undefined && node.attrs !== null && !isObject(node.attrs)) {
            add(`${path}.attrs must be an object.`)
        }
        if (node.marks !== undefined) {
            if (!Array.isArray(node.marks)) {
                add(`${path}.marks must be a list.`)
            } else {
                node.marks.forEach((mark, index) => {
                    if (!isObject(mark) || typeof mark.type !== 'string' || !MARK_TYPES.has(mark.type)) {
                        add(`${path}.marks[${index}] isn't a mark the editor has.`)
                    }
                })
            }
        }
        if (node.content !== undefined) {
            if (!Array.isArray(node.content)) {
                add(`${path}.content must be a list.`)
            } else {
                node.content.forEach((child, index) => visit(child, `${path}.content[${index}]`, type))
            }
        }
    }
    visit(doc, 'doc', null)
    return problems
}

/**
 * The saved form of a document: the same email as an old-editor design, so it stays editable there if the new editor
 * is turned off, with the document and the html it rendered alongside it.
 */
export function designForDocument(doc: JSONContent, html: string): Record<string, any> | null {
    if (isEmailDocEmpty(doc)) {
        return null
    }
    const document: EmailDocument = {
        version: emailDocumentVersion(doc),
        doc,
        html,
    }
    return { ...emailDocumentToUnlayer(doc), [EMAIL_DOCUMENT_DESIGN_KEY]: document }
}

export function documentPlainText(doc: JSONContent, html: string, onError?: (error: unknown) => void): string {
    try {
        return renderEmailText(doc)
    } catch (error) {
        onError?.(error)
        // The text part only stands in for the html in mail apps that can't show it, so it never stops a save.
        return htmlToEmailText(html)
    }
}

export interface RenderedEmailDocument {
    html: string
    text: string
    design: Record<string, any> | null
}

/** What the editor stores when someone saves this document. */
export function renderEmailDocument(doc: JSONContent): RenderedEmailDocument {
    const safe = safeEmailDoc(doc)
    const html = renderEmailHtml(safe)
    return { html, text: documentPlainText(safe, html), design: designForDocument(safe, html) }
}
