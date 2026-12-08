import { JSONContent, generateJSON } from '@tiptap/core'

import { EmailBlockStyle, EmailSides } from '@posthog/email-document/emailDocument'

import { buildEmailExtensions } from './emailExtensions'
import { parseLiquidOutput } from './emailVariables'
import { align, compact, mostCommon, parsePx } from './unlayerStyleValues'

const LIQUID_OUTPUT = /(\{\{[^{}]+?\}\})/g

function cssPx(value: string | undefined, fontSize: number): number | undefined {
    const match = /^(-?\d*\.?\d+)(px|em|rem|%|pt)?$/.exec(value?.trim() ?? '')
    if (!match) {
        return value?.trim() === 'normal' ? 0 : undefined
    }
    const number = parseFloat(match[1])
    const pixels =
        match[2] === 'em'
            ? number * fontSize
            : match[2] === 'rem'
              ? number * 16
              : match[2] === '%'
                ? (number * fontSize) / 100
                : match[2] === 'pt'
                  ? (number * 4) / 3
                  : number
    return Math.round(pixels * 100) / 100
}

function chipsInText(nodes: JSONContent[] | undefined): JSONContent[] | undefined {
    return nodes?.flatMap((node) => {
        if (node.type === 'text' && node.text && LIQUID_OUTPUT.test(node.text)) {
            LIQUID_OUTPUT.lastIndex = 0
            return node.text
                .split(LIQUID_OUTPUT)
                .filter(Boolean)
                .map((part): JSONContent => {
                    const match = part.match(/^\{\{(?!-)([^{}]*[^{}-])\}\}$/)
                    return match
                        ? { type: 'variable', attrs: parseLiquidOutput(match[1]), marks: node.marks }
                        : { ...node, text: part }
                })
        }
        LIQUID_OUTPUT.lastIndex = 0
        return node.content ? [{ ...node, content: chipsInText(node.content) }] : [node]
    })
}

function listItemGapOf(list: Element, fontSize: number): number {
    const gaps = Array.from(list.children).map((item) => Math.max(0, cssSides(cssOf(item), 'margin', fontSize).bottom))
    return gaps.length ? Number(mostCommon(gaps.map(String))) : 0
}

/** A heading or button label can wrap its text in one styled paragraph, whose styling then belongs to the block. */
export function labelStyleOf(html: string, fontSize: number): EmailBlockStyle {
    const body = new DOMParser().parseFromString(html, 'text/html').body
    const only = body.children.length === 1 && !body.children[0].previousSibling ? body.children[0] : null
    if (!only || !['P', 'DIV', 'SPAN'].includes(only.tagName) || only.nextSibling) {
        return {}
    }
    const css = cssOf(only)
    return {
        color: css['color'] || undefined,
        fontWeight: css['font-weight'] ? parseFontWeight(css['font-weight']) : undefined,
        lineHeight: lineHeightPercent(css['line-height'], fontSize),
        textAlign: align(css['text-align']),
    }
}

/**
 * Bold text at its own weight, such as 600, keeps that weight. The editor's text style carries it, and only reads it
 * from a span.
 */
function keepFontWeights(root: Element): void {
    root.querySelectorAll('strong[style], b[style]').forEach((element) => {
        if (!/^[1-9]00$/.test((element as HTMLElement).style.fontWeight)) {
            return
        }
        const span = element.ownerDocument.createElement('span')
        span.setAttribute('style', element.getAttribute('style') ?? '')
        span.append(...Array.from(element.childNodes))
        element.replaceWith(span)
    })
}

export function inlineContent(html: string): JSONContent[] {
    const body = new DOMParser().parseFromString(html, 'text/html').body
    Array.from(body.children).forEach((child) => {
        if (child.tagName === 'P' || child.tagName === 'DIV') {
            ;(child as HTMLElement).style.removeProperty('font-weight')
        }
    })
    keepFontWeights(body)
    const blocks = chipsInText(generateJSON(body.innerHTML, buildEmailExtensions('')).content) ?? []
    return blocks.flatMap((block, index): JSONContent[] => [
        ...(index > 0 ? [{ type: 'hardBreak' }] : []),
        ...(block.content ?? []),
    ])
}

const IGNORED_CSS =
    /^(-webkit-|-moz-|-ms-|mso-|font-variant|font-stretch|font-kerning|font-feature|font-optical|font-synthesis|orphans|widows|text-indent|word-spacing|white-space|text-decoration-(color|style|thickness)|caret|box-sizing|text-size-adjust|word-wrap|overflow-wrap|word-break|text-rendering|outline|text-align-last)/
const NO_EFFECT = /^(0|0px|none|transparent|normal|auto|inherit|baseline|inline|initial|unset)(\s+(0|0px|none))*$/i
const INLINE_CSS = new Set([
    'color',
    'font-size',
    'font-family',
    'font-weight',
    'font-style',
    'text-decoration',
    'text-decoration-line',
    'letter-spacing',
    'line-height',
    'background-color',
    'text-transform',
])
const BLOCK_CSS = new Set([
    'color',
    'font-size',
    'font-family',
    'font-weight',
    'font-style',
    'line-height',
    'letter-spacing',
    'text-align',
    'text-transform',
    'margin',
    'margin-top',
    'margin-right',
    'margin-bottom',
    'margin-left',
    'margin-block',
    'margin-block-start',
    'margin-block-end',
    'padding',
    'padding-top',
    'padding-right',
    'padding-bottom',
    'padding-left',
    'background-color',
])
const INLINE_TAGS = new Set(['SPAN', 'A', 'STRONG', 'B', 'EM', 'I', 'U', 'S', 'STRIKE', 'DEL', 'BR', 'FONT', 'CODE'])
const HEADING_SIZE: Record<string, number> = { H1: 2, H2: 1.5, H3: 1.17, H4: 1, H5: 0.83, H6: 0.67 }
const HEADING_MARGIN: Record<string, number> = { H1: 0.67, H2: 0.83, H3: 1, H4: 1.33, H5: 1.67, H6: 2.33 }

function cssOf(element: Element): Record<string, string> {
    const declarations: Record<string, string> = {}
    for (const declaration of (element.getAttribute('style') ?? '').split(';')) {
        const colon = declaration.indexOf(':')
        if (colon > 0) {
            declarations[declaration.slice(0, colon).trim().toLowerCase()] = declaration
                .slice(colon + 1)
                .replace(/!important/i, '')
                .trim()
        }
    }
    return declarations
}

function canKeepCss(css: Record<string, string>, supported: Set<string>): boolean {
    return Object.entries(css).every(([name, value]) => {
        if (IGNORED_CSS.test(name) || NO_EFFECT.test(value)) {
            return true
        }
        if (name === 'font-size' && !/^-?[\d.]+px$/.test(value)) {
            return false
        }
        if (name === 'text-align' && !['left', 'center', 'right', 'start'].includes(value)) {
            return false
        }
        return supported.has(name)
    })
}

/** A link opted out of click tracking. The editor's links can't carry that, so the text has to stay as written. */
function isUntrackedLink(element: Element): boolean {
    return (
        element.tagName === 'A' &&
        (element.getAttribute('clicktracking')?.toLowerCase() === 'off' ||
            element.hasAttribute('data-ph-no-track') ||
            element.hasAttribute('ses:no-track'))
    )
}

export function hasUntrackedLink(html: string): boolean {
    const links = new DOMParser().parseFromString(html, 'text/html').body.querySelectorAll('a')
    return Array.from(links).some(isUntrackedLink)
}

function canKeepInline(element: Element, insideBold = false): boolean {
    return Array.from(element.children).every((child) => {
        if (!INLINE_TAGS.has(child.tagName) || isUntrackedLink(child)) {
            return false
        }
        const css = cssOf(child)
        const weight = css['font-weight']
        const isBold = insideBold || ['STRONG', 'B'].includes(child.tagName)
        if (insideBold && weight && /^(normal|[1-4]00)$/.test(weight)) {
            return false
        }
        return canKeepCss(css, INLINE_CSS) && canKeepInline(child, isBold)
    })
}

function canKeepTree(block: Element): boolean {
    if (!canKeepCss(cssOf(block), BLOCK_CSS)) {
        return false
    }
    if (block.tagName === 'UL' || block.tagName === 'OL') {
        return Array.from(block.children).every(
            (item) =>
                item.tagName === 'LI' &&
                Object.keys(cssOf(item)).every((name) => IGNORED_CSS.test(name) || name.startsWith('margin')) &&
                Array.from(item.children).every((child) =>
                    isUntrackedLink(child)
                        ? false
                        : INLINE_TAGS.has(child.tagName)
                          ? canKeepCss(cssOf(child), INLINE_CSS) && canKeepInline(child)
                          : child.tagName === 'P' && canKeepCss(cssOf(child), BLOCK_CSS) && canKeepInline(child)
                )
        )
    }
    return canKeepInline(block)
}

function cssSides(css: Record<string, string>, name: string, fontSize: number): EmailSides {
    const length = (value: string | undefined, fallback: number): number => {
        if (!value) {
            return fallback
        }
        const number = parseFloat(value)
        return !Number.isFinite(number) ? fallback : value.endsWith('em') ? number * fontSize : number
    }
    const parts = (css[name] ?? '').split(/\s+/).filter(Boolean)
    const [t, r = t, b = t, l = r] = parts
    const block = (css[`${name}-block`] ?? '').split(/\s+/).filter(Boolean)
    const blockStart = css[`${name}-block-start`] ?? block[0]
    const blockEnd = css[`${name}-block-end`] ?? block[1] ?? block[0]
    return {
        top: length(css[`${name}-top`] ?? blockStart ?? t, -1),
        right: length(css[`${name}-right`] ?? r, -1),
        bottom: length(css[`${name}-bottom`] ?? blockEnd ?? b, -1),
        left: length(css[`${name}-left`] ?? l, -1),
    }
}

function lineHeightPercent(value: string | undefined, fontSize: number): number | undefined {
    if (!value || !/\d/.test(value)) {
        return undefined
    }
    const number = parseFloat(value)
    return value.endsWith('%')
        ? number
        : value.endsWith('px')
          ? (number / fontSize) * 100
          : Math.round(number * 10000) / 100
}

/**
 * Turns the old editor's rich text into blocks, keeping each paragraph's own styling and the space between them.
 * If it uses anything the blocks can't hold, it stays as the markup it already is.
 */
export function richTextBlocks(html: string, style: EmailBlockStyle, paragraphMargins = false): JSONContent[] {
    const body = new DOMParser().parseFromString(html, 'text/html').body
    let wrapper: HTMLElement | null = null
    for (const child of Array.from(body.childNodes)) {
        const isInline = child.nodeType === 3 || (child.nodeType === 1 && INLINE_TAGS.has((child as Element).tagName))
        if (isInline) {
            if (child.nodeType === 3 && !child.textContent?.trim() && !wrapper) {
                child.remove()
                continue
            }
            wrapper = wrapper ?? body.insertBefore(body.ownerDocument.createElement('p'), child)
            wrapper.appendChild(child)
        } else {
            wrapper = null
        }
    }
    // A paragraph holding only spaces (not a line break or &nbsp;) has no height in the old editor.
    const hasHeight = (element: Element): boolean =>
        !['P', 'DIV'].includes(element.tagName) ||
        /[^ \t\n\r\f]/.test(element.textContent ?? '') ||
        !!element.querySelector('br, img') ||
        !!(element as HTMLElement).getAttribute('style')?.match(/padding|height|border|margin[^;]*[1-9]/)
    const all = Array.from(body.children)
    const elements = all.some(hasHeight) ? all.filter(hasHeight) : all
    const supported = elements.every(
        (element) =>
            (element.tagName === 'P' ||
                element.tagName === 'DIV' ||
                element.tagName === 'UL' ||
                element.tagName === 'OL' ||
                element.tagName in HEADING_SIZE) &&
            canKeepTree(element)
    )
    if (!supported) {
        return [textAsHtmlBlock(html, style)]
    }
    const baseSize = style.fontSize ?? 14
    const padding = style.padding ?? { top: 0, right: 0, bottom: 0, left: 0 }
    const parsed = elements.map((element) => {
        const css = cssOf(element)
        const headingSize = HEADING_SIZE[element.tagName]
        const fontSize = css['font-size']
            ? (cssPx(css['font-size'], baseSize) ?? baseSize)
            : headingSize
              ? headingSize * baseSize
              : baseSize
        const isList = element.tagName === 'UL' || element.tagName === 'OL'
        const defaultMargin = headingSize
            ? HEADING_MARGIN[element.tagName] * fontSize
            : isList || (paragraphMargins && element.tagName === 'P')
              ? fontSize
              : 0
        const margin = cssSides(css, 'margin', fontSize)
        const inner = cssSides(css, 'padding', fontSize)
        const number = <T>(value: number, fallback: T): number | T => (value >= 0 ? value : fallback)
        return {
            element,
            css,
            fontSize,
            headingSize,
            isList,
            marginTop: number(margin.top, defaultMargin),
            // The last item's own spacing merges into the list's bottom margin, so only the larger one shows.
            marginBottom: isList
                ? Math.max(number(margin.bottom, defaultMargin), listItemGapOf(element, fontSize)) -
                  listItemGapOf(element, fontSize)
                : number(margin.bottom, defaultMargin),
            sides: {
                right: number(margin.right, 0) + number(inner.right, 0),
                // A list's own left padding is where its bullets go, so it becomes the list indent instead.
                left: number(margin.left, 0) + (isList ? 0 : number(inner.left, 0)),
                top: number(inner.top, 0),
                bottom: number(inner.bottom, 0),
            },
            listIndent: isList ? number(inner.left, 40) : undefined,
            listItemGap: isList ? listItemGapOf(element, fontSize) : undefined,
        }
    })
    const extensions = buildEmailExtensions('')
    return parsed.flatMap((block, index) => {
        const { element, css } = block
        const previous = parsed[index - 1]
        const next = parsed[index + 1]
        const top = previous ? Math.max(previous.marginBottom, block.marginTop) : padding.top + block.marginTop
        const bottom = next ? 0 : padding.bottom + block.marginBottom
        const fontWeight = css['font-weight'] ? parseFontWeight(css['font-weight']) : undefined
        const blockStyle = compact({
            ...style,
            color: css['color'] || style.color,
            fontSize: block.fontSize,
            fontFamily: css['font-family'] || style.fontFamily,
            fontWeight: fontWeight ?? (block.headingSize ? 700 : style.fontWeight),
            // The old editor's `* { line-height: inherit }` hands down a fixed height, worked out from the block's size.
            lineHeight:
                lineHeightPercent(css['line-height'], block.fontSize) ??
                (style.lineHeight !== undefined ? (style.lineHeight * baseSize) / block.fontSize : undefined),
            letterSpacing: css['letter-spacing']
                ? (cssPx(css['letter-spacing'], block.fontSize) ?? style.letterSpacing)
                : style.letterSpacing,
            textAlign: align(css['text-align']) ?? style.textAlign,
            uppercase: css['text-transform'] === 'uppercase' ? true : style.uppercase,
            backgroundColor: css['background-color'] || style.backgroundColor,
            listIndent: block.listIndent,
            listItemGap: block.listItemGap,
            padding: {
                top: top + block.sides.top,
                right: padding.right + block.sides.right,
                bottom: bottom + block.sides.bottom,
                left: padding.left + block.sides.left,
            },
        })
        // The email has only three heading sizes, so a smaller heading is a bold paragraph with its own size.
        ;(element as HTMLElement).style?.removeProperty('font-weight')
        keepFontWeights(element)
        const source =
            element.tagName === 'DIV' || block.headingSize === undefined
                ? element.tagName === 'DIV'
                    ? `<p>${element.innerHTML}</p>`
                    : element.outerHTML
                : ['H1', 'H2', 'H3'].includes(element.tagName)
                  ? element.outerHTML
                  : `<p>${element.innerHTML}</p>`
        const nodes = chipsInText(generateJSON(source, extensions).content) ?? []
        return nodes.map((node) => ({ ...node, attrs: { ...node.attrs, emailStyle: blockStyle } }))
    })
}

function parseFontWeight(value: string): number | undefined {
    if (value === 'bold' || value === 'bolder') {
        return 700
    }
    if (value === 'normal') {
        return 400
    }
    return parsePx(value)
}

/** Text the editor can't hold faithfully stays as the markup it already is, so nothing about it changes. */
export function textAsHtmlBlock(html: string, style: EmailBlockStyle): JSONContent {
    const textCss = [
        style.fontFamily ? `font-family:${style.fontFamily.replace(/"/g, "'")}` : '',
        style.fontSize ? `font-size:${style.fontSize}px` : '',
        style.fontWeight ? `font-weight:${style.fontWeight}` : '',
        style.lineHeight ? `line-height:${style.lineHeight}%` : '',
        style.letterSpacing ? `letter-spacing:${style.letterSpacing}px` : '',
        style.color ? `color:${style.color}` : '',
        style.textAlign ? `text-align:${style.textAlign}` : '',
    ]
        .filter(Boolean)
        .join(';')
    return {
        type: 'emailHtml',
        attrs: {
            html: `<div style="${textCss}">${html}</div>`,
            emailStyle: compact({ padding: style.padding, fontUrl: style.fontUrl, inheritText: true }),
        },
    }
}
