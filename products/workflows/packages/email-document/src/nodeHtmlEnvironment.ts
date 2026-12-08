import { decodeHTML } from 'entities'
import { type DefaultTreeAdapterMap, parse, serialize, serializeOuter } from 'parse5'

import type { HtmlEnvironment } from './htmlEnvironment'

type ParentNode = DefaultTreeAdapterMap['parentNode']
type Element = DefaultTreeAdapterMap['element']

function styleElements(node: ParentNode): Element[] {
    const found: Element[] = []
    for (const child of node.childNodes) {
        if ('tagName' in child && child.tagName === 'style') {
            found.push(child)
        }
        if ('childNodes' in child) {
            found.push(...styleElements(child))
        }
    }
    return found
}

function removeStyles(node: ParentNode): void {
    node.childNodes = node.childNodes.filter((child) => !('tagName' in child && child.tagName === 'style'))
    for (const child of node.childNodes) {
        if ('childNodes' in child) {
            removeStyles(child)
        }
    }
}

/** The same parsing a browser does, from parse5, the spec's own parser. */
export const nodeHtmlEnvironment: HtmlEnvironment = {
    decodeEntities: (text) => decodeHTML(text.replace(/\r\n?/g, '\n')),
    splitHtmlDocument(html) {
        const doc = parse(html)
        const htmlElement = doc.childNodes.find(
            (child): child is Element => 'tagName' in child && child.tagName === 'html'
        )
        const body = htmlElement?.childNodes.find(
            (child): child is Element => 'tagName' in child && child.tagName === 'body'
        )
        const styles = styleElements(doc)
            .map((style) => serializeOuter(style))
            .join('')
        if (!body) {
            return { styles, body: '' }
        }
        removeStyles(body)
        return { styles, body: serialize(body) }
    },
}
