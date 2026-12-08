import type { JSONContent } from '@tiptap/core'

import { objectsEqual } from 'lib/utils/objects'

import {
    EmailBackgroundImage,
    EmailBlockStyle,
    EmailPageStyle,
    EmailPhoneStyle,
    CSS_SAFE_URL,
    EmailSides,
    EmailTextAlign,
    EmailVisibility,
    SECTION_PADDING,
    emailFontUrls,
    isEmailDocEmpty,
    resolvePageStyle,
} from './emailDocument'
import { DEFAULT_MENU_PADDING_X, DEFAULT_MENU_PADDING_Y, safeMenuAttrs } from './emailMenu'
import { safeSocialAttrs, socialIconHref, socialIconUrl, socialNetwork } from './emailSocialIcons'
import { VIDEO_PLAY_BUTTON_SIZE, playButtonUrl, safeVideoAttrs, videoThumbnail } from './emailVideo'
import { changesLiquidValue, htmlToEmailText } from './htmlToEmailText'
import { encodeLiquidQuotes } from './liquidQuotes'

const LIQUID_SEGMENT = /(\{\{[\s\S]*?\}\}|\{%[\s\S]*?%\})/g
const LIQUID_TAG = /\{%[\s\S]*?%\}/g
const LIQUID_TAGS_BETWEEN_ROWS = /(<\/tr>|<table\b[^>]*>)\s*(?:\{%[\s\S]*?%\}\s*)+(?=<tr\b|<\/table>)/g
const FULL_HTML_DOCUMENT = /<\s*(html|body|!doctype)\b/i
const SAFE_LINK = /^(https?:|mailto:|tel:|#|\/)/i
const SAFE_IMAGE = /^(https?:|\/)/i
// A url can be a Liquid or a Hog expression, so anything starting with a brace is left for the send to fill.
const STARTS_WITH_TEMPLATE = /^\s*\{/
const SAFE_COLOR = /^(#[0-9a-f]{3,8}|rgba?\([\d\s.,%]+\)|[a-z]+)$/i

const COLUMN_GAP = 16
const DEFAULT_BLOCK_SIDES: EmailSides = { top: 8, right: 0, bottom: 8, left: 0 }
const NO_SIDES: EmailSides = { top: 0, right: 0, bottom: 0, left: 0 }
const BUTTON_PADDING_X = 24
const BUTTON_PADDING_Y = 12

function isOnlyLiquidTags(text: string): boolean {
    return text.trim().startsWith('{%') && text.replace(LIQUID_TAG, '').trim() === ''
}

export function isFullHtmlDocument(html: string): boolean {
    return FULL_HTML_DOCUMENT.test(html)
}

/** Text between table rows gets moved out of the table by a browser, so a preview leaves out what Liquid would remove. */
export function withoutLiquidBetweenRows(html: string): string {
    return html.replace(LIQUID_TAGS_BETWEEN_ROWS, '$1')
}

function escapeOutsideLiquid(text: string, escape: (segment: string) => string): string {
    return text
        .split(LIQUID_SEGMENT)
        .map((segment, index) => (index % 2 === 1 ? segment : escape(segment)))
        .join('')
}

function escapeText(text: string): string {
    return escapeOutsideLiquid(text, (segment) =>
        segment.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    )
}

function escapeAttribute(text: string): string {
    // A double quote ends the attribute even inside a Liquid tag. The send path decodes entities in Liquid tags.
    return escapeOutsideLiquid(text, (segment) =>
        segment.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    ).replace(/"/g, '&quot;')
}

export function safeEmailLink(url: unknown): string {
    if (typeof url !== 'string') {
        return ''
    }
    const trimmed = url.trim()
    if (STARTS_WITH_TEMPLATE.test(trimmed) || SAFE_LINK.test(trimmed)) {
        return trimmed
    }
    // A bare domain is what people type. Anything with its own scheme (javascript:, data:) isn't allowed.
    return /^[^\s:/]+\.[^\s:]+/.test(trimmed) ? `https://${trimmed}` : ''
}

export function safeImage(url: unknown): string {
    if (typeof url !== 'string') {
        return ''
    }
    const trimmed = url.trim()
    return STARTS_WITH_TEMPLATE.test(trimmed) || SAFE_IMAGE.test(trimmed) ? trimmed : ''
}

export function safeColor(color: unknown, fallback = ''): string {
    return typeof color === 'string' && SAFE_COLOR.test(color.trim()) ? color.trim() : fallback
}

function safeCssValue(value: unknown): string {
    return String(value).replace(/[;"<>{}]/g, '')
}

function withLinkStyle(ctx: RenderContext, style: EmailBlockStyle): RenderContext {
    return {
        ...ctx,
        linkUnderline: style.linkUnderline ?? ctx.linkUnderline,
        page: style.linkColor ? { ...ctx.page, linkColor: style.linkColor } : ctx.page,
    }
}

function safeFont(font: string): string {
    return font.replace(/[;"<>{}]/g, '')
}

function px(value: unknown, fallback = 0): number {
    const number = typeof value === 'number' ? value : Number(value)
    return Number.isFinite(number) ? Math.max(0, Math.round(number * 100) / 100) : fallback
}

/** A multiple rather than a percentage, which larger text inside the block would inherit as a fixed height and overlap. */
export function lineHeightCss(percent: unknown, fallback = 0): string {
    return String(Math.round(px(percent, fallback) * 100) / 10000)
}

/** Letter spacing is the one length that can tighten text, so it keeps its sign. */
function signedPx(value: unknown): number {
    const number = Number(value)
    return Number.isFinite(number) ? Math.round(number * 100) / 100 : 0
}

function sides(value: EmailSides): string {
    return `${px(value.top)}px ${px(value.right)}px ${px(value.bottom)}px ${px(value.left)}px`
}

function css(properties: Record<string, string | number | undefined | null | false>): string {
    return Object.entries(properties)
        .filter(([, value]) => value !== undefined && value !== null && value !== false && value !== '')
        .map(([key, value]) => `${key}:${value}`)
        .join(';')
}

const STYLE_COLORS = [
    'color',
    'backgroundColor',
    'borderColor',
    'linkColor',
    'hoverColor',
    'hoverBackgroundColor',
] as const
const STYLE_NUMBERS = [
    'fontSize',
    'lineHeight',
    'letterSpacing',
    'fontWeight',
    'borderRadius',
    'borderWidth',
    'width',
    'columnGap',
    'listIndent',
    'listItemGap',
    'lineWidth',
    'buttonWidth',
    'innerPaddingX',
    'innerPaddingY',
    'imageScale',
] as const
const PHONE_KEYS = [
    'padding',
    'fontSize',
    'lineHeight',
    'textAlign',
    'width',
    'imageScale',
    'buttonWidth',
    'innerPaddingX',
    'innerPaddingY',
    'borderRadius',
    'backgroundColor',
] as const
const STYLE_FLAGS = ['uppercase', 'linkUnderline', 'inheritText', 'noStack'] as const

function safeSides(value: unknown): EmailSides | undefined {
    if (!value || typeof value !== 'object') {
        return undefined
    }
    const sides = value as Record<string, unknown>
    return { top: px(sides.top), right: px(sides.right), bottom: px(sides.bottom), left: px(sides.left) }
}

/**
 * Keeps only the block style values the editor itself can write. A style can arrive from a paste or another writer,
 * and the canvas puts it straight into the app page, so nothing else may get through.
 */
export function safeEmailStyle(value: unknown): EmailBlockStyle | null {
    if (!value || typeof value !== 'object' || Array.isArray(value)) {
        return null
    }
    const raw = value as Record<string, unknown>
    const style: Record<string, unknown> = {}
    for (const key of STYLE_COLORS) {
        const color = safeColor(raw[key])
        if (color) {
            style[key] = color
        }
    }
    for (const key of STYLE_NUMBERS) {
        if (raw[key] !== undefined && raw[key] !== null && Number.isFinite(Number(raw[key]))) {
            style[key] = Number(raw[key])
        }
    }
    for (const key of STYLE_FLAGS) {
        if (typeof raw[key] === 'boolean') {
            style[key] = raw[key]
        }
    }
    if (typeof raw.fontFamily === 'string') {
        style.fontFamily = safeFont(raw.fontFamily).replace(/[()\\]/g, '')
    }
    if (typeof raw.fontUrl === 'string' && /^https:\/\/[^\s"'()<>]+$/i.test(raw.fontUrl)) {
        style.fontUrl = raw.fontUrl
    }
    if (raw.textAlign === 'left' || raw.textAlign === 'center' || raw.textAlign === 'right') {
        style.textAlign = raw.textAlign
    }
    if (safeSides(raw.padding)) {
        style.padding = safeSides(raw.padding)
    }
    if (safeSides(raw.borderSides)) {
        style.borderSides = safeSides(raw.borderSides)
    }
    const phone = raw.phone && raw.phone !== value ? safeEmailStyle(raw.phone) : null
    const phoneStyle = Object.fromEntries(
        PHONE_KEYS.filter((key) => phone?.[key] !== undefined).map((key) => [key, phone?.[key]])
    )
    if (Object.keys(phoneStyle).length) {
        style.phone = phoneStyle
    }
    return style as EmailBlockStyle
}

const CSS_LENGTH = /^-?\d+(\.\d+)?(px|em|%)?$/

function safeTextStyleMark(attrs: Record<string, any>): Record<string, any> {
    const clean: Record<string, any> = {}
    for (const [key, value] of Object.entries(attrs)) {
        if (value === null || value === undefined) {
            clean[key] = value
        } else if (key === 'color' || key === 'highlight') {
            clean[key] = safeColor(value) || null
        } else if (key === 'fontSize') {
            clean[key] = Number.isFinite(Number(value)) ? Number(value) : null
        } else if (key === 'fontWeight') {
            clean[key] = [100, 200, 300, 400, 500, 600, 700, 800, 900].includes(Number(value)) ? Number(value) : null
        } else if (key === 'fontFamily') {
            clean[key] = safeFont(String(value)).replace(/[()\\]/g, '')
        } else if (key === 'letterSpacing' || key === 'lineHeight') {
            clean[key] = CSS_LENGTH.test(String(value).trim()) ? String(value).trim() : null
        } else if (key === 'textTransform') {
            clean[key] = ['uppercase', 'lowercase', 'capitalize', 'none'].includes(value) ? value : null
        } else {
            clean[key] = null
        }
    }
    return clean
}

/** Who sees a block, with anything else dropped. The condition goes into the email as written, never into the app page. */
export function safeEmailVisibility(value: unknown): EmailVisibility | null {
    if (!value || typeof value !== 'object' || Array.isArray(value)) {
        return null
    }
    const raw = value as Record<string, any>
    const visibility: EmailVisibility = {}
    const condition = raw.condition
    if (condition && typeof condition === 'object' && typeof condition.before === 'string') {
        visibility.condition = {
            before: condition.before,
            after: typeof condition.after === 'string' ? condition.after : '',
            ...(typeof condition.label === 'string' && condition.label ? { label: condition.label } : {}),
        }
    }
    if (raw.hideDesktop === true) {
        visibility.hideDesktop = true
    }
    if (raw.hideMobile === true) {
        visibility.hideMobile = true
    }
    return Object.keys(visibility).length ? visibility : null
}

/**
 * A saved document with every style value checked, so one written by the API or another person can't put its own
 * CSS into the app page once the editor shows it.
 */
export function safeEmailDoc(node: JSONContent): JSONContent {
    const attrs = node.attrs ? { ...node.attrs } : undefined
    if (attrs && 'emailStyle' in attrs) {
        attrs.emailStyle = safeEmailStyle(attrs.emailStyle)
    }
    if (attrs && 'emailVisibility' in attrs) {
        attrs.emailVisibility = safeEmailVisibility(attrs.emailVisibility)
    }
    if (attrs && node.type === 'emailColumn' && 'ratio' in attrs) {
        attrs.ratio = Number(attrs.ratio) || 1
    }
    if (attrs && node.type === 'emailSpacer' && 'backgroundColor' in attrs) {
        attrs.backgroundColor = safeColor(attrs.backgroundColor) || null
    }
    if (attrs && node.type === 'emailSocial') {
        Object.assign(attrs, safeSocialAttrs(attrs))
    }
    if (attrs && node.type === 'emailMenu') {
        Object.assign(attrs, safeMenuAttrs(attrs))
    }
    if (attrs && node.type === 'emailVideo') {
        Object.assign(attrs, safeVideoAttrs(attrs))
    }
    return {
        ...node,
        ...(attrs ? { attrs } : {}),
        ...(node.marks
            ? {
                  marks: node.marks.map((mark) =>
                      mark.type === 'textStyle' && mark.attrs
                          ? { ...mark, attrs: safeTextStyleMark(mark.attrs) }
                          : mark.type === 'link' && mark.attrs && 'color' in mark.attrs
                            ? { ...mark, attrs: { ...mark.attrs, color: safeColor(mark.attrs.color) || null } }
                            : mark
                  ),
              }
            : {}),
        ...(node.content ? { content: node.content.map(safeEmailDoc) } : {}),
    }
}

function styleOf(node: JSONContent): EmailBlockStyle {
    return safeEmailStyle(node.attrs?.emailStyle) ?? {}
}

interface RenderContext {
    page: EmailPageStyle
    contentWidth: number
    linkUnderline?: boolean
    /** Hover rules for the email's head, one per button that changes color under the pointer. */
    hoverRules?: string[]
    phoneRules?: string[]
}

function textFromNodes(nodes: JSONContent[] | undefined): string {
    return (nodes ?? []).map((node) => node.text ?? textFromNodes(node.content)).join('')
}

function renderVariable(node: JSONContent): string {
    const expression = String(node.attrs?.expression ?? '')
        .replace(/\}\}/g, '')
        .trim()
    if (!expression) {
        return ''
    }
    const fallback = node.attrs?.fallback
    if (typeof fallback === 'string' && fallback !== '') {
        return `{{ ${expression} | default: '${fallback.replace(/\\/g, '\\\\').replace(/'/g, "\\'")}' }}`
    }
    return `{{ ${expression} }}`
}

function wrapMarks(html: string, node: JSONContent, ctx: RenderContext): string {
    return (node.marks ?? []).reduceRight((inner, mark) => {
        switch (mark.type) {
            case 'bold':
                // Text at its own weight is bold already, and a <strong> around it would make it 700.
                return (node.marks ?? []).some((other) => other.type === 'textStyle' && other.attrs?.fontWeight)
                    ? inner
                    : `<strong>${inner}</strong>`
            case 'italic':
                return `<em>${inner}</em>`
            case 'underline':
                return `<u>${inner}</u>`
            case 'strike':
                return `<s>${inner}</s>`
            case 'code':
                if (ctx.page.oldEditorStyles) {
                    return `<code>${inner}</code>`
                }
                return `<code style="font-family:'Courier New',Courier,monospace;color:#111111;background-color:#f2f2f2;padding:1px 4px;border-radius:3px">${inner}</code>`
            case 'textStyle': {
                const style = css({
                    color: safeColor(mark.attrs?.color),
                    'font-size': mark.attrs?.fontSize ? `${px(mark.attrs.fontSize)}px` : undefined,
                    'font-family': mark.attrs?.fontFamily ? safeFont(String(mark.attrs.fontFamily)) : undefined,
                    'font-weight': mark.attrs?.fontWeight ? px(mark.attrs.fontWeight) : undefined,
                    'letter-spacing': mark.attrs?.letterSpacing ? safeCssValue(mark.attrs.letterSpacing) : undefined,
                    'line-height': mark.attrs?.lineHeight ? safeCssValue(mark.attrs.lineHeight) : undefined,
                    'background-color': safeColor(mark.attrs?.highlight),
                    'text-transform': mark.attrs?.textTransform ? safeCssValue(mark.attrs.textTransform) : undefined,
                })
                return style ? `<span style="${style}">${inner}</span>` : inner
            }
            case 'link': {
                const href = safeEmailLink(mark.attrs?.href)
                if (!href) {
                    return inner
                }
                const color =
                    mark.attrs?.color ?? (node.marks ?? []).find((other) => other.type === 'textStyle')?.attrs?.color
                const underline = mark.attrs?.underline !== false && ctx.linkUnderline !== false
                return `<a href="${escapeAttribute(href)}" target="_blank" style="color:${safeColor(color, ctx.page.linkColor)};text-decoration:${underline ? 'underline' : 'none'}">${inner}</a>`
            }
            default:
                return inner
        }
    }, html)
}

function renderInline(nodes: JSONContent[] | undefined, ctx: RenderContext): string {
    return (nodes ?? [])
        .map((node) => {
            switch (node.type) {
                case 'text':
                    return wrapMarks(escapeText(node.text ?? ''), node, ctx)
                case 'variable':
                    return wrapMarks(renderVariable(node), node, ctx)
                case 'hardBreak':
                    return '<br />'
                default:
                    return ''
            }
        })
        .join('')
}

function textProperties(style: EmailBlockStyle, ctx: RenderContext, fontSize: number): Record<string, any> {
    return {
        'font-family': safeFont(style.fontFamily ?? ctx.page.fontFamily),
        'font-weight': style.fontWeight,
        'font-size': `${px(style.fontSize, fontSize)}px`,
        'line-height': lineHeightCss(style.lineHeight, ctx.page.lineHeight),
        color: safeColor(style.color, ctx.page.textColor),
        'letter-spacing': style.letterSpacing ? `${signedPx(style.letterSpacing)}px` : undefined,
        'text-transform': style.uppercase ? 'uppercase' : undefined,
        // A table grows to fit its longest word, so a long link would otherwise widen the whole email.
        'overflow-wrap': 'anywhere',
        'word-break': 'break-word',
    }
}

const PHONE_WIDTH = 480

const IMAGE_MARGINS: Record<EmailTextAlign, string> = {
    left: 'margin-left: 0 !important; margin-right: 0 !important;',
    center: 'margin-left: auto !important; margin-right: auto !important;',
    right: 'margin-left: auto !important; margin-right: 0 !important;',
}

function phoneCss(node: JSONContent, phone: EmailPhoneStyle, className: string): string[] {
    const cell = `.${className}`
    const rules: string[] = []
    const cellCss = css({
        padding: phone.padding ? `${sides(phone.padding)} !important` : undefined,
        'text-align': phone.textAlign ? `${phone.textAlign} !important` : undefined,
    })
    if (cellCss) {
        rules.push(`${cell} { ${cellCss}; }`)
    }
    const textCss = css({
        'font-size': phone.fontSize ? `${px(phone.fontSize)}px !important` : undefined,
        'line-height': phone.lineHeight ? `${lineHeightCss(phone.lineHeight)} !important` : undefined,
    })
    if (node.type === 'emailImage') {
        const imageCss = [
            phone.imageScale
                ? `width: ${px(phone.imageScale)}% !important; max-width: ${phone.width ? `${px(phone.width)}px` : `${px(phone.imageScale)}%`} !important;`
                : '',
            phone.textAlign ? IMAGE_MARGINS[phone.textAlign] : '',
        ]
            .join(' ')
            .trim()
        if (imageCss) {
            rules.push(`${cell} img { ${imageCss} }`)
        }
    } else if (node.type === 'emailButton') {
        const label = `${cell} td > a, ${cell} td > span`
        if (phone.buttonWidth) {
            rules.push(`${cell} table { width: ${Math.min(px(phone.buttonWidth), 100)}% !important; }`)
            rules.push(`${label} { display: block !important; }`)
        }
        const labelCss = [
            textCss,
            phone.innerPaddingX !== undefined || phone.innerPaddingY !== undefined
                ? `padding: ${px(phone.innerPaddingY)}px ${px(phone.innerPaddingX)}px !important`
                : '',
        ]
            .filter(Boolean)
            .join(';')
        if (labelCss) {
            rules.push(`${label} { ${labelCss}; }`)
        }
    } else if (textCss) {
        rules.push(
            `${['p', 'h1', 'h2', 'h3', 'ul', 'ol', 'li', '> div'].map((tag) => `${cell} ${tag}`).join(', ')} { ${textCss}; }`
        )
    }
    return rules
}

function withPhoneStyle(node: JSONContent, html: string, ctx: RenderContext): string {
    const phone = styleOf(node).phone
    if (!phone || !ctx.phoneRules || !html.startsWith('<tr><td ')) {
        return html
    }
    const className = `ph-m-${ctx.phoneRules.length + 1}`
    const rules = phoneCss(node, phone, className)
    if (!rules.length) {
        return html
    }
    ctx.phoneRules.push(...rules)
    return `<tr><td class="${className}" ${html.slice('<tr><td '.length)}`
}

function blockCell(style: EmailBlockStyle, inner: string, defaultPadding: EmailSides = DEFAULT_BLOCK_SIDES): string {
    const align = style.textAlign ?? 'left'
    const background = safeColor(style.backgroundColor)
    const attributes = [`align="${align}"`, background ? `bgcolor="${background}"` : ''].filter(Boolean).join(' ')
    const cellCss = css({
        padding: sides(style.padding ?? defaultPadding),
        'text-align': align,
        'background-color': background,
        'border-radius': style.borderRadius ? `${px(style.borderRadius)}px` : undefined,
        border: style.borderWidth
            ? `${px(style.borderWidth)}px solid ${safeColor(style.borderColor, '#e5e5e5')}`
            : undefined,
    })
    return `<tr><td ${attributes} style="${cellCss}">${inner}</td></tr>`
}

function renderList(node: JSONContent, ctx: RenderContext): string {
    const tag = node.type === 'orderedList' ? 'ol' : 'ul'
    const style = styleOf(node)
    const items = (node.content ?? [])
        .map((item) => {
            const parts = (item.content ?? []).map((child) =>
                child.type === 'bulletList' || child.type === 'orderedList'
                    ? renderList(child, ctx)
                    : renderInline(child.content, ctx)
            )
            return `<li style="margin:0 0 ${px(style.listItemGap, 4)}px 0">${parts.join('')}</li>`
        })
        .join('')
    // Outlook on Windows ignores list padding and then has no room left to draw the bullets or numbers.
    const listCss = css({
        margin: `0 0 0 ${px(style.listIndent, 24)}px`,
        padding: 0,
        ...textProperties(style, ctx, ctx.page.fontSize),
    })
    const start = tag === 'ol' ? Math.floor(px(node.attrs?.start, 1)) : 1
    return `<${tag}${start > 1 ? ` start="${start}"` : ''} style="${listCss}">${items}</${tag}>`
}

export function headingSize(level: number, page: EmailPageStyle): number {
    return level === 1 ? page.h1Size : level === 2 ? page.h2Size : page.h3Size
}

/**
 * A resized image keeps its share of the width on a phone, as in the old editor, and one at its own size fills it.
 * The height is for Outlook on Windows, which ignores height:auto and squashes an image that has no height of its own.
 */
function imageSizing(
    node: JSONContent,
    width: number,
    available: number
): { cssWidth: string; heightAttribute: string } {
    const naturalWidth = px(node.attrs?.naturalWidth)
    const naturalHeight = px(node.attrs?.naturalHeight)
    const resized = width < available && width !== naturalWidth
    const scale = styleOf(node).imageScale
    return {
        cssWidth: scale
            ? `${Math.min(px(scale), 100)}%`
            : resized
              ? `${Math.round((width / available) * 1000) / 10}%`
              : '100%',
        heightAttribute:
            naturalWidth && naturalHeight ? ` height="${Math.round((width * naturalHeight) / naturalWidth)}"` : '',
    }
}

function renderImage(node: JSONContent, ctx: RenderContext): string {
    const style = styleOf(node)
    const padding = style.padding ?? NO_SIDES
    const src = safeImage(node.attrs?.src)
    if (!src) {
        return ''
    }
    const available = Math.max(1, ctx.contentWidth - px(padding.left) - px(padding.right))
    const width = Math.min(px(style.width ?? node.attrs?.naturalWidth, available) || available, available)
    const align = style.textAlign ?? 'left'
    const { cssWidth, heightAttribute } = imageSizing(node, width, available)
    const imageCss = css({
        display: 'block',
        width: cssWidth,
        'max-width': `${width}px`,
        height: 'auto',
        border: 0,
        outline: 'none',
        'text-decoration': 'none',
        'border-radius': style.borderRadius ? `${px(style.borderRadius)}px` : undefined,
        'margin-left': align === 'left' ? undefined : 'auto',
        'margin-right': align === 'right' ? undefined : align === 'center' ? 'auto' : undefined,
    })
    const image = `<img src="${escapeAttribute(src)}" alt="${escapeAttribute(String(node.attrs?.alt ?? ''))}" width="${width}"${heightAttribute} style="${imageCss}" />`
    const href = safeEmailLink(node.attrs?.href)
    const inner = href ? `<a href="${escapeAttribute(href)}" target="_blank">${image}</a>` : image
    return blockCell({ ...style, borderRadius: undefined, borderWidth: undefined }, inner, NO_SIDES)
}

export function socialIconsHtml(rawAttrs: Record<string, any> | undefined, align: EmailTextAlign = 'center'): string {
    const { icons, iconStyle, iconSize, spacing } = safeSocialAttrs(rawAttrs)
    const cells = icons.map((icon, index) => {
        const label = socialNetwork(icon.network)?.label ?? icon.network
        const image = `<img src="${escapeAttribute(socialIconUrl(icon.network, iconStyle))}" alt="${escapeAttribute(label)}" width="${iconSize}" height="${iconSize}" style="display:block;border:0;outline:none;text-decoration:none;width:${iconSize}px;height:${iconSize}px" />`
        const href = safeEmailLink(socialIconHref(icon))
        const linked = href ? `<a href="${escapeAttribute(href)}" target="_blank">${image}</a>` : image
        return `<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="display:inline-table;vertical-align:top;margin:0 ${index === icons.length - 1 ? 0 : spacing}px 0 0"><tr><td>${linked}</td></tr></table>`
    })
    // Each icon is its own inline table so they wrap on a narrow screen. Outlook on Windows ignores inline tables, so
    // it gets one row of cells.
    return `<div style="text-align:${align};font-size:0;line-height:0"><!--[if mso]><table role="presentation" align="${align}" cellpadding="0" cellspacing="0" border="0"><tr><td><![endif]-->${cells.join(`<!--[if mso]></td><td style="padding-left:${spacing}px"><![endif]-->`)}<!--[if mso]></td></tr></table><![endif]--></div>`
}

const MENU_SEPARATOR_CLASS = 'ph-menu-sep'

function menuItemsHtml(
    rawAttrs: Record<string, any> | undefined,
    style: EmailBlockStyle,
    page: EmailPageStyle
): string {
    const { items, layout, separator } = safeMenuAttrs(rawAttrs)
    const vertical = layout === 'vertical'
    const align = style.textAlign ?? 'center'
    const padding = `${px(style.innerPaddingY, DEFAULT_MENU_PADDING_Y)}px ${px(style.innerPaddingX, DEFAULT_MENU_PADDING_X)}px`
    const itemCss = css({
        display: vertical ? 'block' : 'inline-block',
        padding,
        'font-family': safeFont(style.fontFamily ?? page.fontFamily),
        'font-size': `${px(style.fontSize, page.fontSize)}px`,
        'font-weight': style.fontWeight ? px(style.fontWeight) : undefined,
        'line-height': 'normal',
        'letter-spacing': style.letterSpacing ? `${signedPx(style.letterSpacing)}px` : undefined,
    })
    const textColor = safeColor(style.color, page.textColor)
    const linkColor = safeColor(style.linkColor, page.linkColor)
    // Outlook on Windows ignores padding on a link and inline blocks, so it gets a table whose cells carry the padding.
    const cell = (inner: string): string =>
        vertical
            ? `<!--[if mso]><tr><td style="padding:${padding}"><![endif]-->${inner}<!--[if mso]></td></tr><![endif]-->`
            : `<!--[if mso]><td style="padding:${padding}"><![endif]-->${inner}<!--[if mso]></td><![endif]-->`
    const links = items.map((item) => {
        const text = escapeText(item.text)
        const href = safeEmailLink(item.url)
        return cell(
            href
                ? `<a href="${escapeAttribute(href)}" target="_blank" style="${itemCss};color:${linkColor};text-decoration:none">${text}</a>`
                : `<span style="${itemCss};color:${textColor}">${text}</span>`
        )
    })
    // Hidden on phones, where the links can wrap onto more lines, as in the old editor.
    const between =
        separator && !vertical
            ? cell(
                  `<span class="${MENU_SEPARATOR_CLASS}" style="${itemCss};color:${textColor}">${escapeText(separator)}</span>`
              )
            : ''
    const table = `<table role="presentation" border="0" cellpadding="0" cellspacing="0" align="${align}">`
    return `<div style="text-align:${align};font-size:0">${
        vertical ? `<!--[if mso]>${table}<![endif]-->` : `<!--[if mso]>${table}<tr><![endif]-->`
    }${links.join(between)}${vertical ? '<!--[if mso]></table><![endif]-->' : '<!--[if mso]></tr></table><![endif]-->'}</div>`
}

function renderMenu(node: JSONContent, ctx: RenderContext): string {
    const style = styleOf(node)
    if (!safeMenuAttrs(node.attrs).items.length) {
        return ''
    }
    const hideSeparator = `.${MENU_SEPARATOR_CLASS} { display: none !important; }`
    if (ctx.phoneRules && !ctx.phoneRules.includes(hideSeparator)) {
        ctx.phoneRules.push(hideSeparator)
    }
    return blockCell(
        { ...style, textAlign: style.textAlign ?? 'center', borderRadius: undefined, borderWidth: undefined },
        menuItemsHtml(node.attrs, style, ctx.page)
    )
}

const VIDEO_CLASS = 'ph-video'

/**
 * A recipient's value can fill a Liquid URL with any scheme, such as `javascript:`. The send path finds this marker
 * and removes the tag's URL when it is not an http(s) link (see `removeNonWebUrls` in the nodejs email helpers).
 */
function webUrlCheck(url: string): string {
    return STARTS_WITH_LIQUID.test(url) ? ' data-ph-web-url' : ''
}

/**
 * A video is its thumbnail linked to the video, since email apps can't play one. The play button sits on top of the
 * thumbnail as the cell's background, and Outlook on Windows, which ignores backgrounds, gets a VML shape instead.
 */
function renderVideo(node: JSONContent, ctx: RenderContext): string {
    const style = styleOf(node)
    const attrs = safeVideoAttrs(node.attrs)
    const thumbnail = safeImage(videoThumbnail(attrs))
    if (!thumbnail) {
        return ''
    }
    const padding = style.padding ?? DEFAULT_BLOCK_SIDES
    const available = Math.max(1, ctx.contentWidth - px(padding.left) - px(padding.right))
    const width = Math.min(px(style.width, available) || available, available)
    const align = style.textAlign ?? 'center'
    const href = safeEmailLink(attrs.url)
    const linkCheck = webUrlCheck(href)
    const thumbnailCheck = webUrlCheck(thumbnail)
    const linked = (inner: string, linkCss = ''): string =>
        href
            ? `<a href="${escapeAttribute(href)}"${linkCheck} target="_blank"${linkCss ? ` style="${linkCss}"` : ''}>${inner}</a>`
            : inner
    let inner: string
    // A play button that opens nothing would look broken, so without a link the thumbnail goes out as a plain image.
    if (!attrs.playButton || !href) {
        const imageCss = css({
            display: 'block',
            width: '100%',
            'max-width': `${width}px`,
            height: 'auto',
            border: 0,
            outline: 'none',
            'text-decoration': 'none',
            'margin-left': align === 'left' ? undefined : 'auto',
            'margin-right': align === 'center' ? 'auto' : undefined,
        })
        inner = linked(
            `<img src="${escapeAttribute(thumbnail)}"${thumbnailCheck} alt="${escapeAttribute(attrs.alt)}" width="${width}" style="${imageCss}" />`
        )
    } else {
        const height = Math.round((width * 9) / 16)
        const size = VIDEO_PLAY_BUTTON_SIZE
        const source = escapeAttribute(thumbnail)
        const play = `<img src="${escapeAttribute(playButtonUrl())}" alt="${escapeAttribute(attrs.alt || 'Play video')}" width="${size}" height="${size}" style="display:inline-block;border:0;outline:none;text-decoration:none;width:${size}px;height:${size}px" />`
        const cellCss = css({
            height: `${height}px`,
            'background-color': '#000000',
            // A Liquid thumbnail still reaches email apps through the cell's background attribute and Outlook's fill.
            'background-image': CSS_SAFE_URL.test(thumbnail) ? `url('${source}')` : undefined,
            'background-size': 'cover',
            'background-position': 'center center',
            'background-repeat': 'no-repeat',
            'text-align': 'center',
            // The old editor's page styles set every cell to the top.
            'vertical-align': 'middle',
        })
        // A phone narrows the video, so its height follows the width there instead of staying fixed.
        const phoneHeight = `.${VIDEO_CLASS} td { height: auto !important; padding: calc(28.125% - ${size / 2}px) 0 !important; }`
        if (ctx.phoneRules && !ctx.phoneRules.includes(phoneHeight)) {
            ctx.phoneRules.push(phoneHeight)
        }
        const table = `<table class="${VIDEO_CLASS}" role="presentation" width="${width}" align="${align}" cellpadding="0" cellspacing="0" border="0" style="width:100%;max-width:${width}px"><tr><td background="${source}"${thumbnailCheck} bgcolor="#000000" width="${width}" height="${height}" valign="middle" align="center" style="${cellCss}">${play}</td></tr></table>`
        // Outlook on Windows ignores text-align on a div inside the VML text box, so a table cell centers the play button.
        const outlook = `<v:rect xmlns:v="urn:schemas-microsoft-com:vml" fill="true" stroke="false" style="width:${width}px;height:${height}px;"><v:fill type="frame" aspect="atleast" src="${source}"${thumbnailCheck} color="#000000" /><v:textbox inset="0,0,0,0" style="v-text-anchor:middle"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr><td align="center" valign="middle" height="${height}" style="text-align:center">${linked(play)}</td></tr></table></v:textbox></v:rect>`
        inner = `<!--[if mso]>${outlook}<![endif]--><!--[if !mso]><!-->${linked(table, 'display:block;text-decoration:none')}<!--<![endif]-->`
    }
    return blockCell({ ...style, textAlign: align, borderRadius: undefined, borderWidth: undefined }, inner)
}

function buttonHoverClass(style: EmailBlockStyle, background: string, color: string, ctx: RenderContext): string {
    const hoverBackground = safeColor(style.hoverBackgroundColor)
    const hoverColor = safeColor(style.hoverColor)
    const changes = (hoverBackground && hoverBackground !== background) || (hoverColor && hoverColor !== color)
    if (!changes || !ctx.hoverRules) {
        return ''
    }
    const className = `ph-button-${ctx.hoverRules.length + 1}`
    ctx.hoverRules.push(
        `.${className}:hover { background-color: ${hoverBackground || background} !important; }\n.${className}:hover a, .${className}:hover span { color: ${hoverColor || color} !important; }`
    )
    return className
}

function renderButton(node: JSONContent, ctx: RenderContext): string {
    const style = styleOf(node)
    const href = safeEmailLink(node.attrs?.href)
    const background = safeColor(style.backgroundColor, ctx.page.buttonBackgroundColor)
    const color = safeColor(style.color, ctx.page.buttonTextColor)
    const radius = px(style.borderRadius, ctx.page.buttonBorderRadius)
    const paddingX = px(style.innerPaddingX, BUTTON_PADDING_X)
    const paddingY = px(style.innerPaddingY, BUTTON_PADDING_Y)
    const borderColor = safeColor(style.borderColor, background)
    const borderSides = style.borderSides
    const border = !borderSides && style.borderWidth ? `${px(style.borderWidth)}px solid ${borderColor}` : undefined
    const sideBorders = borderSides
        ? Object.fromEntries(
              (['top', 'right', 'bottom', 'left'] as const).map((side) => [
                  `border-${side}`,
                  px(borderSides[side]) ? `${px(borderSides[side])}px solid ${borderColor}` : undefined,
              ])
          )
        : {}
    // Word draws one stroke around its rounded shape, so a button with uneven sides gets the thinnest of them.
    const strokeWidth = borderSides
        ? Math.min(
              ...Object.values(borderSides)
                  .map((width) => px(width))
                  .filter((width) => width > 0)
          )
        : px(style.borderWidth)
    const label = renderInline(node.content, { ...ctx, page: { ...ctx.page, linkColor: color } })
    if (!label) {
        return ''
    }
    const fullWidth = style.buttonWidth ? Math.min(px(style.buttonWidth), 100) : null
    const linkCss = css({
        display: fullWidth ? 'block' : 'inline-block',
        'text-align': 'center',
        padding: `${paddingY}px ${paddingX}px`,
        ...textProperties(
            { ...style, color, fontWeight: px(style.fontWeight, 600), lineHeight: style.lineHeight ?? 120 },
            ctx,
            ctx.page.fontSize
        ),
        'text-decoration': 'none',
        'border-radius': `${radius}px`,
    })
    // The cell carries the color and padding for Outlook, which ignores padding on a link and any corner radius.
    const cellCss = css({
        'background-color': background,
        'border-radius': `${radius}px`,
        'mso-padding-alt': `${paddingY}px ${paddingX}px`,
        border,
        ...sideBorders,
    })
    const anchor = href
        ? `<a href="${escapeAttribute(href)}" target="_blank" style="${linkCss}">${label}</a>`
        : `<span style="${linkCss}">${label}</span>`
    const buttonFontSize = px(style.fontSize, ctx.page.fontSize)
    const labelText = textFromNodes(node.content)
    // Word ignores border-radius, and only a VML shape gets rounded corners there. A shape can't size itself to its
    // label, so a label that depends on a variable stays square rather than risk being cut off.
    const hasVariable = (node.content ?? []).some((child) => child.type === 'variable') || labelText.includes('{')
    const outlookButton =
        radius > 0 && href && !hasVariable
            ? (() => {
                  const height = Math.round(buttonFontSize * ((style.lineHeight ?? 120) / 100) + paddingY * 2)
                  const width = fullWidth
                      ? Math.round((ctx.contentWidth * fullWidth) / 100)
                      : Math.ceil(labelText.length * buttonFontSize * 0.62) + paddingX * 2
                  const arc = Math.min(50, Math.round((radius / Math.min(height, width)) * 100))
                  return `<!--[if mso]><v:roundrect xmlns:v="urn:schemas-microsoft-com:vml" xmlns:w="urn:schemas-microsoft-com:office:word" href="${escapeAttribute(href)}" style="height:${height}px;v-text-anchor:middle;width:${width}px;" arcsize="${arc}%" ${Number.isFinite(strokeWidth) && strokeWidth > 0 ? `strokecolor="${borderColor}" strokeweight="${strokeWidth}px"` : 'stroke="f"'} fillcolor="${background}"><w:anchorlock/><center style="color:${color};font-family:${safeFont(style.fontFamily ?? ctx.page.fontFamily).replace(/'/g, '')};font-size:${buttonFontSize}px;font-weight:${px(style.fontWeight, 600)}">${escapeText(labelText)}</center></v:roundrect><![endif]-->`
              })()
            : ''
    const tableWidth = fullWidth ? ` width="${fullWidth}%"` : ''
    const hoverClass = buttonHoverClass(style, background, color, ctx)
    const button = `<table role="presentation"${tableWidth} border="0" cellpadding="0" cellspacing="0" style="${fullWidth ? `width:${fullWidth}%;` : ''}display:inline-table;border-collapse:separate"><tr><td${hoverClass ? ` class="${hoverClass}"` : ''} align="center" bgcolor="${background}" style="${cellCss}">${anchor}</td></tr></table>`
    return blockCell(
        { textAlign: style.textAlign, padding: style.padding ?? { ...DEFAULT_BLOCK_SIDES, top: 12, bottom: 12 } },
        outlookButton ? `${outlookButton}<!--[if !mso]><!-->${button}<!--<![endif]-->` : button
    )
}

function renderColumns(node: JSONContent, ctx: RenderContext): string {
    const style = styleOf(node)
    const padding = style.padding ?? NO_SIDES
    const columns = node.content ?? []
    const available = Math.max(1, ctx.contentWidth - px(padding.left) - px(padding.right))
    const totalRatio = columns.reduce((total, column) => total + (px(column.attrs?.ratio, 1) || 1), 0) || 1
    const gap = columns.length > 1 ? px(style.columnGap, COLUMN_GAP) : 0
    const widths = columns.map((column) => Math.floor((available * (px(column.attrs?.ratio, 1) || 1)) / totalRatio))
    // Each column is an inline-block capped at its width, so columns wrap into a stack on a narrow screen without
    // needing a media query (Gmail apps drop those). Outlook ignores inline-block, so it gets a real table instead.
    const cells = columns
        .map((column, index) => {
            const columnStyle = styleOf(column)
            const width = widths[index]
            const columnPadding = columnStyle.padding ?? {
                ...NO_SIDES,
                left: index === 0 ? 0 : gap / 2,
                right: index === columns.length - 1 ? 0 : gap / 2,
            }
            const innerWidth = Math.max(1, width - px(columnPadding.left) - px(columnPadding.right))
            const inner = renderBlockTable(column.content, { ...ctx, contentWidth: innerWidth })
            const background = safeColor(columnStyle.backgroundColor)
            const divCss = css({
                display: 'inline-block',
                // Columns that stay side by side on a phone keep their share of the width instead of a fixed size.
                width: style.noStack ? `${Math.floor((width / available) * 10000) / 100}%` : '100%',
                'max-width': style.noStack ? undefined : `${width}px`,
                'vertical-align': 'top',
                // The cell around the columns zeroes these to close the gaps between inline blocks.
                'font-size': `${ctx.page.fontSize}px`,
                'line-height': ctx.page.oldEditorStyles ? 'normal' : lineHeightCss(ctx.page.lineHeight),
                'background-color': background,
                'box-sizing': 'border-box',
                padding: sides(columnPadding),
                border: columnStyle.borderWidth
                    ? `${px(columnStyle.borderWidth)}px solid ${safeColor(columnStyle.borderColor, '#e5e5e5')}`
                    : undefined,
                'border-radius': columnStyle.borderRadius ? `${px(columnStyle.borderRadius)}px` : undefined,
            })
            // Outlook ignores a div's background and padding, so its cell carries them.
            const msoCell = `<td width="${width}" valign="top"${background ? ` bgcolor="${background}"` : ''} style="padding:${sides(columnPadding)}">`
            const before =
                index === 0
                    ? `<!--[if mso]><table role="presentation" width="${available}" cellpadding="0" cellspacing="0" border="0"><tr>${msoCell}<![endif]-->`
                    : `<!--[if mso]></td>${msoCell}<![endif]-->`
            let className = style.noStack ? '' : columnStyle.padding ? 'ph-col' : 'ph-col ph-col-gap'
            const phone = columnStyle.phone
            const phoneColumnCss = phone
                ? [
                      phone.padding ? `padding: ${sides(phone.padding)} !important;` : '',
                      phone.borderRadius !== undefined ? `border-radius: ${px(phone.borderRadius)}px !important;` : '',
                      safeColor(phone.backgroundColor)
                          ? `background-color: ${safeColor(phone.backgroundColor)} !important;`
                          : '',
                  ]
                      .join(' ')
                      .trim()
                : ''
            if (phoneColumnCss && ctx.phoneRules) {
                const phoneClass = `ph-m-${ctx.phoneRules.length + 1}`
                ctx.phoneRules.push(`.${phoneClass} { ${phoneColumnCss} }`)
                className += ` ${phoneClass}`
            }
            const classAttribute = className.trim() ? ` class="${className.trim()}"` : ''
            return `${before}<div${classAttribute} style="${divCss}">${inner}</div>`
        })
        .join('')
    const outer = `<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr><td style="font-size:0;line-height:0;text-align:left">${cells}<!--[if mso]></td></tr></table><![endif]--></td></tr></table>`
    return blockCell({ ...style, padding }, outer, NO_SIDES)
}

/** One box behind several blocks. Outlook draws a cell's color and padding, so the cell carries them. */
function renderSection(node: JSONContent, ctx: RenderContext): string {
    const style = styleOf(node)
    const padding = style.padding ?? SECTION_PADDING
    const contentWidth = Math.max(
        1,
        ctx.contentWidth - px(padding.left) - px(padding.right) - px(style.borderWidth) * 2
    )
    const cell = blockCell(style, renderBlockTable(node.content, { ...ctx, contentWidth }), SECTION_PADDING)
    // A cell only rounds its corners in a table with separate borders, and the old editor's page styles collapse them.
    return `<tr><td><table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse:separate">${cell}</table></td></tr>`
}

/** A whole document can't sit inside the email's table, so next to other blocks only its styles and body are used. */
function htmlBlockFragment(html: string): string {
    if (!FULL_HTML_DOCUMENT.test(html)) {
        return html
    }
    const doc = new DOMParser().parseFromString(encodeLiquidQuotes(html), 'text/html')
    const styles = Array.from(doc.querySelectorAll('style'))
        .map((style) => style.outerHTML)
        .join('')
    doc.body.querySelectorAll('style').forEach((style) => style.remove())
    return styles + doc.body.innerHTML
}

/** The element inside a text block's cell, which the old editor's text blocks hold as they are. */
function textBlockElement(node: JSONContent, ctx: RenderContext): string | null {
    const style = styleOf(node)
    switch (node.type) {
        case 'paragraph': {
            const inner = renderInline(node.content, ctx) || '&nbsp;'
            const paragraphCss = css({ margin: 0, ...textProperties(style, ctx, ctx.page.fontSize) })
            return `<p style="${paragraphCss}">${inner}</p>`
        }
        case 'heading': {
            const level = Math.min(3, Math.max(1, Number(node.attrs?.level) || 1))
            const headingCss = css({
                margin: 0,
                ...textProperties({ lineHeight: 125, fontWeight: 700, ...style }, ctx, headingSize(level, ctx.page)),
            })
            return `<h${level} style="${headingCss}">${renderInline(node.content, ctx) || '&nbsp;'}</h${level}>`
        }
        case 'bulletList':
        case 'orderedList':
            return renderList(node, ctx)
        case 'blockquote': {
            const children = node.content ?? []
            const inner = children
                .map((child, index) =>
                    child.type === 'paragraph'
                        ? `<p style="${css({ margin: index === children.length - 1 ? 0 : '0 0 8px 0', ...textProperties(style, ctx, ctx.page.fontSize) })}">${renderInline(child.content, ctx) || '&nbsp;'}</p>`
                        : renderBlockTable([child], ctx)
                )
                .join('')
            return `<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr><td style="border-left:3px solid ${safeColor(style.borderColor, '#d0d0d0')};padding:0 0 0 12px">${inner}</td></tr></table>`
        }
        default:
            return null
    }
}

function renderBlock(node: JSONContent, parentCtx: RenderContext): string {
    const style = styleOf(node)
    const ctx = withLinkStyle(parentCtx, style)
    switch (node.type) {
        case 'paragraph': {
            const text = textFromNodes(node.content)
            // A Liquid tag alone on its line (`{% for %}`, `{% endif %}`) is structure, and it must not leave a gap.
            // Only plain text counts: a variable between the tags is content and has to be sent.
            if ((node.content ?? []).every((child) => child.type === 'text') && isOnlyLiquidTags(text)) {
                return text.trim()
            }
            return blockCell(style, textBlockElement(node, ctx) ?? '')
        }
        case 'heading':
        case 'bulletList':
        case 'orderedList':
        case 'blockquote':
            return blockCell(style, textBlockElement(node, ctx) ?? '')
        case 'horizontalRule': {
            const width = px(style.width, 100) || 100
            const line = `<table role="presentation" width="${Math.min(width, 100)}%" align="${style.textAlign ?? 'center'}" cellpadding="0" cellspacing="0" border="0"><tr><td style="border-top:${px(style.lineWidth, 1) || 1}px solid ${safeColor(style.borderColor, '#dddddd')};font-size:1px;line-height:1px">&nbsp;</td></tr></table>`
            return blockCell(
                { ...style, borderColor: undefined, borderWidth: undefined, borderRadius: undefined },
                line
            )
        }
        case 'emailSpacer': {
            const height = px(node.attrs?.height, 24)
            const background = safeColor(node.attrs?.backgroundColor, '')
            return `<tr><td height="${height}"${background ? ` bgcolor="${background}"` : ''} style="height:${height}px;font-size:1px;line-height:1px${background ? `;background-color:${background}` : ''}">&nbsp;</td></tr>`
        }
        case 'emailImage':
            return renderImage(node, ctx)
        case 'emailSocial':
            return safeSocialAttrs(node.attrs).icons.length
                ? blockCell(
                      { ...style, borderRadius: undefined, borderWidth: undefined },
                      socialIconsHtml(node.attrs, style.textAlign ?? 'center'),
                      DEFAULT_BLOCK_SIDES
                  )
                : ''
        case 'emailButton':
            return renderButton(node, ctx)
        case 'emailMenu':
            return renderMenu(node, ctx)
        case 'emailVideo':
            return renderVideo(node, ctx)
        case 'emailColumns':
            return renderColumns(node, ctx)
        case 'emailSection':
            return renderSection(node, ctx)
        case 'emailHtml':
            // Its own markup may not set a font, so it starts from the page's rather than from the email app's. The old
            // editor left the size to the email app, which is 16px.
            return blockCell(
                style,
                `<div style="${style.inheritText ? `font-family:${safeFont(ctx.page.fontFamily)};${ctx.page.oldEditorStyles ? 'font-size:16px;' : ''}overflow-wrap:break-word;word-break:break-word` : css(textProperties({}, ctx, ctx.page.fontSize))}">${htmlBlockFragment(String(node.attrs?.html ?? ''))}</div>`,
                NO_SIDES
            )
        default:
            return ''
    }
}

/** A block that only some people see. A Liquid condition removes it before sending, and the classes on a phone or a desktop. */
function withVisibility(node: JSONContent, html: string): string {
    const visibility = safeEmailVisibility(node.attrs?.emailVisibility)
    if (!visibility || !html) {
        return html
    }
    let wrapped = html
    const classes = [visibility.hideDesktop && 'ph-hide-desktop', visibility.hideMobile && 'ph-hide-mobile']
        .filter(Boolean)
        .join(' ')
    if (classes && wrapped.startsWith('<tr>')) {
        wrapped = `<tr class="${classes}">${wrapped.slice(4)}`
    }
    // Outlook on Windows only runs on desktops and ignores the screen-size rules.
    if (visibility.hideDesktop) {
        wrapped = `<!--[if !mso]><!-->${wrapped}<!--<![endif]-->`
    }
    if (visibility.condition && !isEmptyCondition(visibility.condition.before)) {
        wrapped = `${visibility.condition.before}${wrapped}${visibility.condition.after}`
    }
    return wrapped
}

/** A condition someone started but hasn't written yet. Sent as is, Liquid would refuse the whole email. */
export function isEmptyCondition(before: string): boolean {
    return /^\{%-?\s*(if|unless)?\s*-?%\}$/.test(before.trim()) || !before.trim()
}

function renderBlockRows(nodes: JSONContent[] | undefined, ctx: RenderContext): string {
    return (nodes ?? []).map((node) => withVisibility(node, withPhoneStyle(node, renderBlock(node, ctx), ctx))).join('')
}

function usesScreenSizes(nodes: JSONContent[] | undefined): boolean {
    return (nodes ?? []).some((node) => {
        const visibility = safeEmailVisibility(node.attrs?.emailVisibility)
        return !!(visibility?.hideDesktop || visibility?.hideMobile) || usesScreenSizes(node.content)
    })
}

// The old editor's own rules, so a converted email hides the same blocks at the same widths.
const SCREEN_SIZE_CSS = `@media (min-width: 481px) { .ph-hide-desktop { max-height: 0px; overflow: hidden; display: none !important; } }
@media (max-width: 480px) { .ph-hide-mobile { max-height: 0px; overflow: hidden; display: none !important; } }`

function backgroundImageCss(image: EmailBackgroundImage | null): string {
    if (!image) {
        return ''
    }
    return css({
        'background-image': `url('${image.url.replace(/'/g, '%27')}')`,
        'background-repeat': image.repeat ? 'repeat' : 'no-repeat',
        'background-size': image.size ?? 'auto',
        'background-position': safeCssValue(image.position ?? 'center top'),
    })
}

function renderBlockTable(nodes: JSONContent[] | undefined, ctx: RenderContext): string {
    return `<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">${renderBlockRows(nodes, ctx)}</table>`
}

/** The editor keeps an empty paragraph at the end so there's always somewhere to type. It isn't part of the email. */
export function withoutTrailingEmptyParagraphs(nodes: JSONContent[]): JSONContent[] {
    let end = nodes.length
    while (end > 0 && nodes[end - 1].type === 'paragraph' && !nodes[end - 1].content?.length) {
        end -= 1
    }
    return nodes.slice(0, end)
}

/** The page-wide rules every old-editor email carries, so its custom HTML lays out the way it did. */
export function oldEditorCss(page: EmailPageStyle): string {
    return `table, td, tr { border-collapse: collapse; vertical-align: top; }
p { margin: 0; }
* { line-height: inherit; }
table, td { color: ${safeColor(page.textColor, '#000000')}; }
@media (max-width: 480px) { .hide-mobile { max-height: 0px; overflow: hidden; display: none !important; } }`
}

const COLUMN_STACK_CSS = `  .ph-col { max-width: 100% !important; }
  .ph-col-gap { padding-left: 0 !important; padding-right: 0 !important; }`

function columnBreakpoint(page: EmailPageStyle): number {
    return page.bodyWidth + 20
}

function responsiveCss(page: EmailPageStyle, extra: string[] = []): string {
    const breakpoint = columnBreakpoint(page)
    const custom = page.globalCss.replace(/<\/?style/gi, '')
    return `
body { margin: 0; padding: 0; }
body, table, td, a { -webkit-text-size-adjust: 100%; -ms-text-size-adjust: 100%; }
table, td { mso-table-lspace: 0pt; mso-table-rspace: 0pt; }
img { -ms-interpolation-mode: bicubic; }
a { color: ${safeColor(page.linkColor, '#1d4aff')}; }
a[x-apple-data-detectors='true'] { color: inherit !important; text-decoration: none !important; }
@media only screen and (max-width: ${breakpoint}px) {
  .ph-body { width: 100% !important; }
${COLUMN_STACK_CSS}
}
${page.oldEditorStyles ? oldEditorCss(page) : ''}
${extra.filter(Boolean).join('\n')}
${custom}`.trim()
}

function oldEditorContext(page: EmailPageStyle, contentWidth: number, style: EmailBlockStyle): RenderContext {
    return withLinkStyle({ page, contentWidth }, style)
}

/**
 * A block as the old editor shows it: a text block's element goes in one of its text blocks, and anything else is
 * markup for one of its HTML blocks. A Liquid tag alone on its line stays bare, as it is when sent.
 */
export function oldEditorBlockHtml(
    node: JSONContent,
    page: EmailPageStyle,
    contentWidth: number
): { kind: 'text' | 'html'; html: string } {
    // The old editor keeps who sees a block in its own settings, so the markup leaves it out.
    node = node.attrs?.emailVisibility ? { ...node, attrs: { ...node.attrs, emailVisibility: null } } : node
    const ctx = oldEditorContext(page, contentWidth, styleOf(node))
    if (node.type === 'paragraph' && isOnlyLiquidTags(textFromNodes(node.content))) {
        return { kind: 'html', html: textFromNodes(node.content).trim() }
    }
    const text = textBlockElement(node, ctx)
    if (text !== null) {
        return { kind: 'text', html: text }
    }
    // The old editor's export has no rules for the classes in this markup that hide a block or stack columns.
    const rules = [
        node.type === 'emailColumns'
            ? `@media only screen and (max-width: ${columnBreakpoint(page)}px) {\n${COLUMN_STACK_CSS}\n}`
            : '',
        usesScreenSizes(node.content) ? SCREEN_SIZE_CSS : '',
    ].filter(Boolean)
    const css = rules.length ? `<style>${rules.join('\n')}</style>` : ''
    return { kind: 'html', html: css + renderBlockTable([node], ctx) }
}

/** A button's label as markup, with its variables written out. */
export function oldEditorInlineHtml(nodes: JSONContent[] | undefined, page: EmailPageStyle): string {
    return renderInline(nodes, { page, contentWidth: page.bodyWidth })
}

/** The html of an email that goes out exactly as written, so no page style applies. Null for every other email. */
export function htmlSentAsWritten(doc: JSONContent): string | null {
    const nodes = withoutTrailingEmptyParagraphs(doc.content ?? [])
    const html = String(nodes[0]?.attrs?.html ?? '')
    const page = doc.attrs?.page
    if (
        nodes.length !== 1 ||
        nodes[0].type !== 'emailHtml' ||
        page?.wrapFullHtml ||
        !(isFullHtmlDocument(html) || page?.htmlAsWritten === true)
    ) {
        return null
    }
    // The API trims html when it's saved, and the stored copy in the design has to keep matching it.
    return html.trim()
}

/** The email as it is sent. An empty document renders to nothing, so "no content" checks keep working. */
export function renderEmailHtml(doc: JSONContent): string {
    if (isEmailDocEmpty(doc)) {
        return ''
    }
    const asWritten = htmlSentAsWritten(doc)
    if (asWritten !== null) {
        return asWritten
    }

    const nodes = withoutTrailingEmptyParagraphs(doc.content ?? [])
    const page = resolvePageStyle(doc.attrs?.page)
    const padding = page.bodyPadding
    const bodyWidth = px(page.bodyWidth, 600) || 600
    const ctx: RenderContext = {
        page,
        // A border is drawn inside the body's width, so it takes room from the content too.
        contentWidth: Math.max(1, bodyWidth - px(padding.left) - px(padding.right) - px(page.bodyBorderWidth) * 2),
        hoverRules: [],
        phoneRules: [],
    }
    const blocks = renderBlockTable(nodes, ctx)
    const backgroundImage = page.backgroundImage
    const pageImageCss = backgroundImage?.fullWidth ? backgroundImageCss(backgroundImage) : ''
    const bodyImageCss = backgroundImage && !backgroundImage.fullWidth ? backgroundImageCss(backgroundImage) : ''
    const pageBackground = safeColor(page.backgroundColor, '#ffffff')
    const bodyBackground = safeColor(page.bodyBackgroundColor, '#ffffff')
    const bodyCss = css({
        width: '100%',
        'max-width': `${bodyWidth}px`,
        // The old editor's body kept its width, so content wider than it overflowed instead of widening the email.
        'table-layout': page.oldEditorStyles ? 'fixed' : undefined,
        'background-color': bodyBackground,
        'border-radius': page.bodyBorderRadius ? `${px(page.bodyBorderRadius)}px` : undefined,
        border: page.bodyBorderWidth
            ? `${px(page.bodyBorderWidth)}px solid ${safeColor(page.bodyBorderColor, '#e5e5e5')}`
            : undefined,
    })
    const extraCss = [
        usesScreenSizes(nodes) ? SCREEN_SIZE_CSS : '',
        ...(ctx.hoverRules ?? []),
        ctx.phoneRules?.length ? `@media (max-width: ${PHONE_WIDTH}px) {\n${ctx.phoneRules.join('\n')}\n}` : '',
    ]
    // Declaring light keeps a mail app from recoloring the email in dark mode. Old-editor emails never declared it, so
    // on a converted one that would be a change people notice.
    const colorSchemeMeta = page.oldEditorStyles
        ? ''
        : '<meta name="color-scheme" content="light" />\n<meta name="supported-color-schemes" content="light" />\n'
    // Outlook on Windows falls back to Times New Roman for a font it has to download, instead of the next one listed.
    const fontUrls = emailFontUrls(doc)
    const fontLinks = fontUrls.length
        ? `<!--[if !mso]><!-->\n${fontUrls.map((url) => `<link rel="stylesheet" href="${escapeAttribute(url)}" />\n`).join('')}<!--<![endif]-->\n`
        : ''
    const previewText = page.previewText
        ? `<div style="display:none;max-height:0;max-width:0;overflow:hidden;opacity:0;font-size:1px;line-height:1px;mso-hide:all">${escapeText(page.previewText)}</div>\n`
        : ''
    return `<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Transitional//EN" "http://www.w3.org/TR/xhtml1/DTD/xhtml1-transitional.dtd">
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:v="urn:schemas-microsoft-com:vml" xmlns:o="urn:schemas-microsoft-com:office:office" lang="en">
<head>
<meta http-equiv="Content-Type" content="text/html; charset=UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<meta name="x-apple-disable-message-reformatting" />
${colorSchemeMeta}${fontLinks}<!--[if mso]><xml><o:OfficeDocumentSettings><o:AllowPNG/><o:PixelsPerInch>96</o:PixelsPerInch></o:OfficeDocumentSettings></xml><![endif]-->
<style type="text/css">
${responsiveCss(page, extraCss)}
</style>
</head>
<body style="margin:0;padding:0;background-color:${pageBackground}">
${previewText}<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="${pageBackground}" style="background-color:${pageBackground}${pageImageCss ? `;${pageImageCss}` : ''}"><tr><td align="${page.align}" style="padding:${px(page.padding)}px">
<!--[if mso]><table role="presentation" width="${bodyWidth}" align="${page.align}" cellpadding="0" cellspacing="0" border="0"><tr><td><![endif]-->
<table class="ph-body" role="presentation" width="100%" align="${page.align}" cellpadding="0" cellspacing="0" border="0" bgcolor="${bodyBackground}" style="${bodyCss}${bodyImageCss ? `;${bodyImageCss}` : ''}"><tr><td style="padding:${sides(padding)}">
${blocks}
</td></tr></table>
<!--[if mso]></td></tr></table><![endif]-->
</td></tr></table>
</body>
</html>`
}

/** What a save stores and a send uses. An email nobody has edited keeps its stored html, not a new render. */
export function sentEmailHtml(
    doc: JSONContent,
    saved: { html: string | null | undefined; doc: JSONContent | null | undefined }
): string {
    const blocks = (node: JSONContent): JSONContent[] => withoutTrailingEmptyParagraphs(node.content ?? [])
    const unedited =
        saved.doc && objectsEqual(doc.attrs, saved.doc.attrs) && objectsEqual(blocks(doc), blocks(saved.doc))
    return saved.html && unedited ? saved.html : renderEmailHtml(doc)
}

function inlineNodeText(node: JSONContent): string {
    return node.type === 'variable' ? renderVariable(node) : node.type === 'hardBreak' ? '\n' : (node.text ?? '')
}

function linkHref(node: JSONContent): string {
    return safeEmailLink(node.marks?.find((mark) => mark.type === 'link')?.attrs?.href)
}

function withLinkAddress(label: string, href: string): string {
    const name = label.trim()
    if (!href || href.startsWith('#') || name === href || `mailto:${name}` === href || `tel:${name}` === href) {
        return label
    }
    if (changesLiquidValue(label)) {
        return `${href} ${label}`
    }
    return name ? `${label.trimEnd()} (${href})${label.slice(label.trimEnd().length)}` : `${label}${href}`
}

function inlineText(nodes: JSONContent[] | undefined): string {
    let text = ''
    let label = ''
    let href = ''
    for (const node of nodes ?? []) {
        // A link's text is split wherever its formatting changes, and its address belongs after the whole of it.
        const nodeHref = linkHref(node)
        if (nodeHref !== href) {
            text += withLinkAddress(label, href)
            label = ''
            href = nodeHref
        }
        label += inlineNodeText(node)
    }
    return text + withLinkAddress(label, href)
}

/** The plain-text part goes out too, so a block's condition has to gate its text as well. */
function visibleText(node: JSONContent): string {
    const text = blockText(node)
    const condition = safeEmailVisibility(node.attrs?.emailVisibility)?.condition
    return text && condition && !isEmptyCondition(condition.before)
        ? `${condition.before}${text}${condition.after}`
        : text
}

function blockText(node: JSONContent): string {
    switch (node.type) {
        case 'paragraph':
        case 'heading':
            return inlineText(node.content)
        case 'bulletList':
        case 'orderedList':
            return (node.content ?? [])
                .map((item, index) => {
                    const start = Math.max(1, Math.floor(px(node.attrs?.start, 1)))
                    const marker = node.type === 'orderedList' ? `${start + index}. ` : '- '
                    return marker + (item.content ?? []).map(blockText).join('\n')
                })
                .join('\n')
        case 'blockquote':
            return (node.content ?? []).map((child) => `> ${blockText(child)}`).join('\n')
        case 'horizontalRule':
            return '---'
        case 'emailImage':
            return withLinkAddress(
                String(node.attrs?.alt ?? ''),
                safeImage(node.attrs?.src) ? safeEmailLink(node.attrs?.href) : ''
            )
        case 'emailButton': {
            const href = safeEmailLink(node.attrs?.href)
            const label = inlineText(node.content)
            if (href && changesLiquidValue(label)) {
                return `${href} ${label}`
            }
            return href && label ? `${label}: ${href}` : label
        }
        case 'emailMenu':
            return safeMenuAttrs(node.attrs)
                .items.map((item) => withLinkAddress(item.text, safeEmailLink(item.url)))
                .filter((line) => line.trim())
                .join('\n')
        case 'emailVideo': {
            const video = safeVideoAttrs(node.attrs)
            const href = safeImage(videoThumbnail(video)) ? safeEmailLink(video.url) : ''
            return href ? withLinkAddress(video.alt || 'Watch the video', href) : ''
        }
        case 'emailSocial':
            return safeSocialAttrs(node.attrs)
                .icons.map((icon) => {
                    const href = safeEmailLink(socialIconHref(icon))
                    return href ? withLinkAddress(socialNetwork(icon.network)?.label ?? icon.network, href) : ''
                })
                .filter(Boolean)
                .join('\n')
        case 'emailColumns':
            return (node.content ?? []).map(visibleText).filter(Boolean).join('\n\n')
        case 'emailColumn':
        case 'emailSection':
            return (node.content ?? []).map(visibleText).filter(Boolean).join('\n\n')
        case 'emailHtml':
            return htmlToEmailText(String(node.attrs?.html ?? ''))
        default:
            return ''
    }
}

export function renderEmailText(doc: JSONContent): string {
    if (isEmailDocEmpty(doc)) {
        return ''
    }
    return withoutTrailingEmptyParagraphs(doc.content ?? [])
        .map(visibleText)
        .filter(Boolean)
        .join('\n\n')
}
