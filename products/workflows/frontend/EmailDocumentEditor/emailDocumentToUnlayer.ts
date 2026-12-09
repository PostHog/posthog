import type { JSONContent } from '@tiptap/core'

import { EmailBlockStyle, EmailPageStyle, EmailSides, SECTION_PADDING, resolvePageStyle } from './emailDocument'
import { DEFAULT_MENU_PADDING_X, DEFAULT_MENU_PADDING_Y, safeMenuAttrs } from './emailMenu'
import { safeSocialAttrs, socialNetwork } from './emailSocialIcons'
import { safeVideoAttrs, videoSource, videoThumbnail } from './emailVideo'
import {
    isEmptyCondition,
    oldEditorBlockHtml,
    oldEditorInlineHtml,
    safeEmailLink,
    safeEmailVisibility,
    withoutTrailingEmptyParagraphs,
} from './renderEmailHtml'

const DEFAULT_BLOCK_SIDES: EmailSides = { top: 8, right: 0, bottom: 8, left: 0 }
const NO_SIDES: EmailSides = { top: 0, right: 0, bottom: 0, left: 0 }
const ROW_VALUES: UnlayerValues = {
    columns: false,
    columnsBackgroundColor: '',
    backgroundColor: '',
    backgroundImage: { url: '' },
    padding: '0px',
}

type UnlayerValues = Record<string, any>

interface Content {
    type: string
    values: UnlayerValues
}

/** Hands out the ids the old editor numbers its rows, columns and blocks with, so the same email always gets the same design. */
class Ids {
    counters: Record<string, number> = {}

    next(kind: string): { id: string; meta: { htmlID: string; htmlClassNames: string } } {
        const count = (this.counters[kind] ?? 0) + 1
        this.counters[kind] = count
        return { id: `${kind}_${count}`, meta: { htmlID: `${kind}_${count}`, htmlClassNames: kind } }
    }
}

/** Who sees a block, written the way the old editor stores it on a block or a row. */
function visibilityValues(node: JSONContent): UnlayerValues {
    const visibility = safeEmailVisibility(node.attrs?.emailVisibility)
    if (!visibility) {
        return {}
    }
    return {
        ...(visibility.condition && !isEmptyCondition(visibility.condition.before)
            ? {
                  displayCondition: {
                      label: visibility.condition.label ?? visibility.condition.before,
                      description: '',
                      before: visibility.condition.before,
                      after: visibility.condition.after,
                  },
              }
            : {}),
        ...(visibility.hideDesktop ? { hideDesktop: true } : {}),
        ...(visibility.hideMobile ? { hideMobile: true } : {}),
    }
}

function styleOf(node: JSONContent): EmailBlockStyle {
    return (node.attrs?.emailStyle as EmailBlockStyle | null | undefined) ?? {}
}

function number(value: unknown, fallback: number): number {
    const parsed = typeof value === 'number' ? value : Number(value)
    return Number.isFinite(parsed) ? Math.max(0, parsed) : fallback
}

function sidesCss(value: EmailSides): string {
    return `${number(value.top, 0)}px ${number(value.right, 0)}px ${number(value.bottom, 0)}px ${number(value.left, 0)}px`
}

function addSides(value: EmailSides, extra: EmailSides): EmailSides {
    return {
        top: number(value.top, 0) + extra.top,
        right: number(value.right, 0) + extra.right,
        bottom: number(value.bottom, 0) + extra.bottom,
        left: number(value.left, 0) + extra.left,
    }
}

function webLink(href: string): UnlayerValues {
    return {
        name: 'web',
        attrs: { href: '{{href}}', target: '{{target}}' },
        values: { href, target: '_blank' },
    }
}

/**
 * An image at its own size, capped by its column, is the old editor's automatic width. A fixed percentage instead
 * would shrink it on phones, where this editor lets it fill the screen.
 */
function hasAutomaticWidth(node: JSONContent, available: number): boolean {
    const width = styleOf(node).width
    const naturalWidth = number(node.attrs?.naturalWidth, 0)
    return !width || (naturalWidth > 0 && number(width, 0) === Math.min(naturalWidth, available))
}

function imageContent(node: JSONContent, contentWidth: number, outer: EmailSides): Content | null {
    const style = styleOf(node)
    const padding = style.padding ?? NO_SIDES
    const available = Math.max(1, contentWidth - number(padding.left, 0) - number(padding.right, 0))
    const src = String(node.attrs?.src ?? '')
    if (!src) {
        return null
    }
    const width = style.width ?? node.attrs?.naturalWidth
    const autoWidth = hasAutomaticWidth(node, available)
    const href = safeEmailLink(node.attrs?.href)
    return {
        type: 'image',
        values: {
            src: {
                url: src,
                // The image's own size, as the old editor stores it. A resize is the maxWidth below.
                width: number(node.attrs?.naturalWidth ?? width, contentWidth),
                ...(node.attrs?.naturalHeight ? { height: number(node.attrs.naturalHeight, 0) } : {}),
                autoWidth,
                ...(!autoWidth
                    ? {
                          maxWidth: `${Math.min(100, Math.round((number(style.width, available) / available) * 1000) / 10)}%`,
                      }
                    : {}),
            },
            altText: String(node.attrs?.alt ?? ''),
            textAlign: style.textAlign ?? 'left',
            containerPadding: sidesCss(addSides(padding, outer)),
            ...(href ? { action: webLink(href) } : {}),
        },
    }
}

function buttonBorder(style: EmailBlockStyle, background: string): UnlayerValues {
    const sides = style.borderSides
    if (!sides && !style.borderWidth) {
        return {}
    }
    const border: UnlayerValues = {}
    for (const name of ['Top', 'Right', 'Bottom', 'Left']) {
        const width = sides ? sides[name.toLowerCase() as keyof EmailSides] : style.borderWidth
        border[`border${name}Width`] = `${width ?? 0}px`
        border[`border${name}Style`] = 'solid'
        border[`border${name}Color`] = style.borderColor ?? background
    }
    return { border }
}

function buttonSize(style: EmailBlockStyle): UnlayerValues {
    return style.buttonWidth
        ? { autoWidth: false, width: `${Math.min(100, number(style.buttonWidth, 100))}%` }
        : { autoWidth: true, width: '100%' }
}

function buttonText(style: EmailBlockStyle, page: EmailPageStyle): UnlayerValues {
    return {
        fontSize: `${number(style.fontSize, page.fontSize)}px`,
        fontWeight: number(style.fontWeight, 600),
        lineHeight: `${number(style.lineHeight, 120)}%`,
        ...(style.fontFamily
            ? {
                  fontFamily: {
                      label: style.fontFamily,
                      value: style.fontFamily,
                      ...(style.fontUrl ? { url: style.fontUrl } : {}),
                  },
              }
            : {}),
    }
}

function buttonContent(node: JSONContent, page: EmailPageStyle, outer: EmailSides): Content | null {
    const style = styleOf(node)
    const color = style.color ?? page.buttonTextColor
    const text = oldEditorInlineHtml(node.content, { ...page, linkColor: color })
    if (!text) {
        return null
    }
    const background = style.backgroundColor ?? page.buttonBackgroundColor
    const href = safeEmailLink(node.attrs?.href)
    return {
        type: 'button',
        values: {
            text,
            ...(href ? { href: webLink(href) } : {}),
            buttonColors: {
                color,
                backgroundColor: background,
                hoverColor: style.hoverColor ?? color,
                hoverBackgroundColor: style.hoverBackgroundColor ?? background,
            },
            size: buttonSize(style),
            padding: `${number(style.innerPaddingY, 12)}px ${number(style.innerPaddingX, 24)}px`,
            ...buttonText(style, page),
            borderRadius: `${number(style.borderRadius, page.buttonBorderRadius)}px`,
            ...buttonBorder(style, background),
            textAlign: style.textAlign ?? 'left',
            containerPadding: sidesCss(
                addSides(style.padding ?? { ...DEFAULT_BLOCK_SIDES, top: 12, bottom: 12 }, outer)
            ),
        },
    }
}

function dividerContent(node: JSONContent, outer: EmailSides): Content {
    const style = styleOf(node)
    return {
        type: 'divider',
        values: {
            width: `${Math.min(100, number(style.width, 100) || 100)}%`,
            border: {
                borderTopWidth: `${number(style.lineWidth, 1) || 1}px`,
                borderTopStyle: 'solid',
                borderTopColor: style.borderColor ?? '#dddddd',
            },
            textAlign: style.textAlign ?? 'center',
            containerPadding: sidesCss(addSides(style.padding ?? DEFAULT_BLOCK_SIDES, outer)),
        },
    }
}

/** The old editor's own social block, so "Use old editor" keeps the icons editable there. */
function socialContent(node: JSONContent, outer: EmailSides): Content | null {
    const { icons, iconStyle, iconSize, spacing } = safeSocialAttrs(node.attrs)
    if (!icons.length) {
        return null
    }
    const style = styleOf(node)
    return {
        type: 'social',
        values: {
            icons: {
                iconType: iconStyle,
                icons: icons.map((icon) => ({
                    name: socialNetwork(icon.network)?.label ?? icon.network,
                    url: icon.url,
                })),
            },
            iconSize,
            spacing,
            align: style.textAlign ?? 'center',
            containerPadding: sidesCss(addSides(style.padding ?? DEFAULT_BLOCK_SIDES, outer)),
            ...(style.backgroundColor ? { backgroundColor: style.backgroundColor } : {}),
        },
    }
}

/** The old editor's own video, so "Use old editor" keeps it editable there. */
function videoContent(node: JSONContent, outer: EmailSides): Content {
    const attrs = safeVideoAttrs(node.attrs)
    const url = safeEmailLink(attrs.url)
    const source = videoSource(url)
    return {
        type: 'video',
        values: {
            videoUrl: { url },
            video: {
                url,
                ...(source ? { type: source.provider, videoId: source.id } : {}),
                thumbnail: videoThumbnail(attrs),
            },
            containerPadding: sidesCss(addSides(styleOf(node).padding ?? DEFAULT_BLOCK_SIDES, outer)),
        },
    }
}

/** The old editor's own menu, so "Use old editor" keeps the links editable there. */
function menuContent(node: JSONContent, page: EmailPageStyle, outer: EmailSides): Content | null {
    const { items, layout, separator } = safeMenuAttrs(node.attrs)
    if (!items.length) {
        return null
    }
    const style = styleOf(node)
    return {
        type: 'menu',
        values: {
            menu: {
                // The link as this editor sends it, so a bare domain doesn't become a relative link there.
                items: items.map((item, index) => ({
                    key: String(index + 1),
                    text: item.text,
                    link: webLink(safeEmailLink(item.url)),
                })),
            },
            ...(style.fontFamily
                ? {
                      fontFamily: {
                          label: style.fontFamily,
                          value: style.fontFamily,
                          ...(style.fontUrl ? { url: style.fontUrl } : {}),
                      },
                  }
                : {}),
            fontSize: `${number(style.fontSize, page.fontSize)}px`,
            ...(style.fontWeight ? { fontWeight: number(style.fontWeight, 400) } : {}),
            letterSpacing: `${Number(style.letterSpacing) || 0}px`,
            textColor: style.color ?? page.textColor,
            linkColor: style.linkColor ?? page.linkColor,
            align: style.textAlign ?? 'center',
            layout,
            separator: layout === 'vertical' ? '' : separator,
            padding: `${number(style.innerPaddingY, DEFAULT_MENU_PADDING_Y)}px ${number(style.innerPaddingX, DEFAULT_MENU_PADDING_X)}px`,
            containerPadding: sidesCss(addSides(style.padding ?? DEFAULT_BLOCK_SIDES, outer)),
        },
    }
}

function textContent(node: JSONContent, page: EmailPageStyle, contentWidth: number, outer: EmailSides): Content | null {
    const style = styleOf(node)
    const { kind, html } = oldEditorBlockHtml(node, page, contentWidth)
    if (kind === 'html') {
        return html ? { type: 'html', values: { html, containerPadding: sidesCss(outer) } } : null
    }
    return {
        type: 'text',
        values: {
            text: html,
            textAlign: style.textAlign ?? 'left',
            containerPadding: sidesCss(addSides(style.padding ?? DEFAULT_BLOCK_SIDES, outer)),
            ...(style.backgroundColor ? { backgroundColor: style.backgroundColor } : {}),
        },
    }
}

function blockContent(
    node: JSONContent,
    page: EmailPageStyle,
    contentWidth: number,
    outer: EmailSides = NO_SIDES
): Content | null {
    const content = blockContentOf(node, page, contentWidth, outer)
    return content ? { ...content, values: { ...content.values, ...visibilityValues(node) } } : null
}

function blockContentOf(
    node: JSONContent,
    page: EmailPageStyle,
    contentWidth: number,
    outer: EmailSides
): Content | null {
    switch (node.type) {
        case 'emailImage':
            return imageContent(node, contentWidth, outer)
        case 'emailButton':
            return buttonContent(node, page, outer)
        case 'horizontalRule':
            return dividerContent(node, outer)
        case 'emailMenu':
            return menuContent(node, page, outer)
        case 'emailVideo':
            return videoContent(node, outer)
        case 'emailSocial':
            return socialContent(node, outer)
        case 'emailHtml':
            return {
                type: 'html',
                values: {
                    html: String(node.attrs?.html ?? ''),
                    containerPadding: sidesCss(addSides(styleOf(node).padding ?? NO_SIDES, outer)),
                },
            }
        default:
            return textContent(node, page, contentWidth, outer)
    }
}

function withMeta(content: Content, ids: Ids): Record<string, any> {
    const { id, meta } = ids.next(`u_content_${content.type}`)
    return { id, type: content.type, values: { ...content.values, _meta: meta } }
}

function column(contents: Content[], ids: Ids, values: UnlayerValues): Record<string, any> {
    const { id, meta } = ids.next('u_column')
    return { id, contents: contents.map((content) => withMeta(content, ids)), values: { ...values, _meta: meta } }
}

function row(columns: Record<string, any>[], cells: number[], ids: Ids, values: UnlayerValues): Record<string, any> {
    const { id, meta } = ids.next('u_row')
    return { id, cells, columns, values: { ...values, _meta: meta } }
}

function columnsRow(
    node: JSONContent,
    page: EmailPageStyle,
    contentWidth: number,
    ids: Ids,
    outer: EmailSides
): Record<string, any> {
    const style = styleOf(node)
    const columns = node.content ?? []
    const ratios = columns.map((child) => number(child.attrs?.ratio, 1) || 1)
    const total = ratios.reduce((sum, ratio) => sum + ratio, 0) || 1
    const gap = columns.length > 1 ? number(style.columnGap, 16) : 0
    const unlayerColumns = columns.map((child, index) => {
        const columnStyle = styleOf(child)
        const width = Math.max(1, Math.floor((contentWidth * ratios[index]) / total))
        const padding = columnStyle.padding ?? {
            ...NO_SIDES,
            left: index === 0 ? 0 : gap / 2,
            right: index === columns.length - 1 ? 0 : gap / 2,
        }
        // A row's padding only works above and below it there, so the section's side padding goes on its outer columns.
        const sectionPadding = style.padding ?? NO_SIDES
        const columnOuter = {
            ...outer,
            left: index === 0 ? outer.left + number(sectionPadding.left, 0) : 0,
            right: index === columns.length - 1 ? outer.right + number(sectionPadding.right, 0) : 0,
        }
        const innerWidth = Math.max(1, width - number(padding.left, 0) - number(padding.right, 0))
        const contents = withoutTrailingEmptyParagraphs(child.content ?? [])
            .map((block) =>
                block.type === 'emailColumns'
                    ? ({
                          type: 'html',
                          values: {
                              html: oldEditorBlockHtml(block, page, innerWidth).html,
                              containerPadding: '0px',
                              ...visibilityValues(block),
                          },
                      } as Content)
                    : blockContent(block, page, innerWidth)
            )
            .filter((content): content is Content => !!content)
        return column(contents, ids, {
            padding: sidesCss(addSides(padding, columnOuter)),
            backgroundColor: columnStyle.backgroundColor ?? style.backgroundColor ?? page.bodyBackgroundColor,
            border: buttonBorder(columnStyle, '#e5e5e5').border ?? {},
            ...(columnStyle.borderRadius ? { borderRadius: `${number(columnStyle.borderRadius, 0)}px` } : {}),
        })
    })
    const sectionPadding = style.padding ?? NO_SIDES
    return row(unlayerColumns, ratios, ids, {
        ...ROW_VALUES,
        padding: `${number(sectionPadding.top, 0)}px 0px ${number(sectionPadding.bottom, 0)}px 0px`,
        ...(style.backgroundColor ? { columnsBackgroundColor: style.backgroundColor } : {}),
        ...visibilityValues(node),
    })
}

/** The old editor has no sections, so one becomes a row whose only column draws the box. */
function sectionAsColumns(node: JSONContent): JSONContent {
    const style = styleOf(node)
    return {
        type: 'emailColumns',
        attrs: { emailVisibility: node.attrs?.emailVisibility },
        content: [
            {
                type: 'emailColumn',
                attrs: { emailStyle: { ...style, padding: style.padding ?? SECTION_PADDING } },
                content: node.content,
            },
        ],
    }
}

/**
 * The email as an old-editor design, with the same blocks in the same order, so turning the new editor off leaves
 * every email editable there. The html that goes out is still the new editor's: this design only takes over once
 * someone edits the email in the old editor.
 */
export function emailDocumentToUnlayer(doc: JSONContent): Record<string, any> {
    const page = resolvePageStyle(doc.attrs?.page)
    const ids = new Ids()
    const padding = page.bodyPadding
    const contentWidth = Math.max(1, page.bodyWidth - number(padding.left, 0) - number(padding.right, 0))
    const blocks = withoutTrailingEmptyParagraphs(doc.content ?? [])
    // The body's padding goes on the blocks next to it. Rows with padding of their own would come back to this editor
    // as sections around each block.
    const outer = (index: number): EmailSides => ({
        top: index === 0 ? number(padding.top, 0) : 0,
        right: number(padding.right, 0),
        bottom: index === blocks.length - 1 ? number(padding.bottom, 0) : 0,
        left: number(padding.left, 0),
    })
    const rows = blocks
        .map((block, index) => {
            if (block.type === 'emailColumns') {
                return columnsRow(block, page, contentWidth, ids, outer(index))
            }
            if (block.type === 'emailSection') {
                return columnsRow(sectionAsColumns(block), page, contentWidth, ids, outer(index))
            }
            const content = blockContent(block, page, contentWidth, outer(index))
            return content
                ? row(
                      [
                          column([content], ids, {
                              padding: '0px',
                              backgroundColor: page.bodyBackgroundColor,
                              border: {},
                          }),
                      ],
                      [1],
                      ids,
                      ROW_VALUES
                  )
                : null
        })
        .filter((built): built is Record<string, any> => !!built)

    return {
        counters: ids.counters,
        schemaVersion: 16,
        body: {
            id: 'email-document-body',
            headers: [],
            footers: [],
            rows,
            values: {
                backgroundColor: page.backgroundColor,
                contentWidth: `${page.bodyWidth}px`,
                contentAlign: page.align,
                fontFamily: {
                    label: page.fontFamily,
                    value: page.fontFamily,
                    ...(page.fontUrl ? { url: page.fontUrl } : {}),
                },
                textColor: page.textColor,
                linkStyle: {
                    body: true,
                    linkColor: page.linkColor,
                    linkHoverColor: page.linkColor,
                    linkUnderline: true,
                    linkHoverUnderline: true,
                },
                preheaderText: page.previewText,
                ...(page.backgroundImage
                    ? {
                          backgroundImage: {
                              url: page.backgroundImage.url,
                              fullWidth: page.backgroundImage.fullWidth !== false,
                              repeat: page.backgroundImage.repeat ? 'repeat' : 'no-repeat',
                              size: page.backgroundImage.size ?? 'auto',
                              position: page.backgroundImage.position === 'center center' ? 'center' : 'top-center',
                          },
                      }
                    : {}),
                _meta: { htmlID: 'u_body', htmlClassNames: 'u_body' },
            },
        },
    }
}
