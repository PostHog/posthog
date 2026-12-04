import { JSONContent } from '@tiptap/core'

const isBlankInline = (node: JSONContent): boolean =>
    node.type === 'hardBreak' || (node.type === 'text' && !node.text?.trim())

const isBlankBlock = (node: JSONContent): boolean =>
    node.type === 'paragraph' && (node.content ?? []).every(isBlankInline)

function trimParagraphEdge(node: JSONContent, edge: 'start' | 'end'): JSONContent {
    if (node.type !== 'paragraph' || !node.content) {
        return node
    }
    const content = [...node.content]
    while (content.length > 0 && isBlankInline(edge === 'start' ? content[0] : content[content.length - 1])) {
        if (edge === 'start') {
            content.shift()
        } else {
            content.pop()
        }
    }
    return { ...node, content }
}

/**
 * Drops the empty lines at the start and end of a message: blank paragraphs, and line breaks or
 * spaces at the edges of the first and last paragraph. Code blocks keep their whitespace.
 */
export function trimRichContent(doc: JSONContent): JSONContent {
    const content = [...(doc.content ?? [])]
    while (content.length > 0 && isBlankBlock(content[0])) {
        content.shift()
    }
    while (content.length > 0 && isBlankBlock(content[content.length - 1])) {
        content.pop()
    }
    if (content.length > 0) {
        content[0] = trimParagraphEdge(content[0], 'start')
        content[content.length - 1] = trimParagraphEdge(content[content.length - 1], 'end')
    }
    return { ...doc, content }
}
