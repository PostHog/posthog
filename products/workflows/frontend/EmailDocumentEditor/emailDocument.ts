import type { JSONContent } from '@tiptap/core'

export const EMAIL_DOCUMENT_VERSION = 1

export const EMAIL_DOCUMENT_SECTION_VERSION = 2

/** pinned: stored in saved designs, renaming orphans every document saved under the old key */
export const EMAIL_DOCUMENT_DESIGN_KEY = 'emailDocument'

export interface EmailSides {
    top: number
    right: number
    bottom: number
    left: number
}

export type EmailTextAlign = 'left' | 'center' | 'right'

export interface EmailBlockStyle {
    color?: string
    backgroundColor?: string
    fontFamily?: string
    fontUrl?: string
    fontSize?: number
    lineHeight?: number
    letterSpacing?: number
    uppercase?: boolean
    fontWeight?: number
    textAlign?: EmailTextAlign
    padding?: EmailSides
    borderRadius?: number
    borderWidth?: number
    borderSides?: EmailSides
    borderColor?: string
    width?: number
    columnGap?: number
    linkColor?: string
    linkUnderline?: boolean
    listIndent?: number
    listItemGap?: number
    inheritText?: boolean
    lineWidth?: number
    buttonWidth?: number
    innerPaddingX?: number
    innerPaddingY?: number
    hoverColor?: string
    hoverBackgroundColor?: string
    imageScale?: number
    noStack?: boolean
    phone?: EmailPhoneStyle
}

export type EmailPhoneStyle = Pick<
    EmailBlockStyle,
    | 'padding'
    | 'fontSize'
    | 'lineHeight'
    | 'textAlign'
    | 'width'
    | 'imageScale'
    | 'buttonWidth'
    | 'innerPaddingX'
    | 'innerPaddingY'
    | 'borderRadius'
    | 'backgroundColor'
>

export interface EmailCondition {
    label?: string
    before: string
    after: string
}

export interface EmailVisibility {
    condition?: EmailCondition
    hideDesktop?: boolean
    hideMobile?: boolean
}

export interface EmailBackgroundImage {
    url: string
    repeat?: boolean
    size?: 'cover' | 'contain' | 'auto'
    position?: string
    fullWidth?: boolean
}

export interface EmailPageStyle {
    backgroundColor: string
    padding: number
    align: EmailTextAlign
    bodyBackgroundColor: string
    bodyWidth: number
    bodyPadding: EmailSides
    bodyBorderRadius: number
    bodyBorderWidth: number
    bodyBorderColor: string
    fontFamily: string
    fontUrl: string
    previewText: string
    wrapFullHtml: boolean
    htmlAsWritten: boolean
    oldEditorStyles: boolean
    textColor: string
    fontSize: number
    lineHeight: number
    linkColor: string
    h1Size: number
    h2Size: number
    h3Size: number
    buttonBackgroundColor: string
    buttonTextColor: string
    buttonBorderRadius: number
    globalCss: string
    backgroundImage: EmailBackgroundImage | null
}

const GOOGLE_FONTS = 'https://fonts.googleapis.com/css2?display=swap&family='

export const EMAIL_FONTS: { label: string; value: string; url?: string }[] = [
    { label: 'System', value: "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif" },
    { label: 'Arial', value: 'Arial, Helvetica, sans-serif' },
    { label: 'Georgia', value: "Georgia, 'Times New Roman', serif" },
    { label: 'Tahoma', value: 'Tahoma, Verdana, Segoe, sans-serif' },
    { label: 'Trebuchet MS', value: "'Trebuchet MS', Helvetica, sans-serif" },
    { label: 'Courier New', value: "'Courier New', Courier, monospace" },
    { label: 'Inter', value: 'Inter, Helvetica, Arial, sans-serif', url: `${GOOGLE_FONTS}Inter:wght@400;600;700` },
    { label: 'Lato', value: 'Lato, Helvetica, Arial, sans-serif', url: `${GOOGLE_FONTS}Lato:wght@400;700` },
    {
        label: 'Montserrat',
        value: 'Montserrat, Helvetica, Arial, sans-serif',
        url: `${GOOGLE_FONTS}Montserrat:wght@400;600;700`,
    },
    {
        label: 'Open Sans',
        value: "'Open Sans', Helvetica, Arial, sans-serif",
        url: `${GOOGLE_FONTS}Open+Sans:wght@400;600;700`,
    },
    {
        label: 'Playfair Display',
        value: "'Playfair Display', Georgia, serif",
        url: `${GOOGLE_FONTS}Playfair+Display:wght@400;700`,
    },
    { label: 'Roboto', value: 'Roboto, Helvetica, Arial, sans-serif', url: `${GOOGLE_FONTS}Roboto:wght@400;500;700` },
    {
        label: 'Ubuntu',
        value: "'Ubuntu',Tahoma,Verdana,Segoe,sans-serif",
        url: 'https://fonts.googleapis.com/css?family=Ubuntu:300,400,500,700',
    },
]

function sameFont(a: string, b: string): boolean {
    const normalize = (value: string): string => value.replace(/['"\s]/g, '').toLowerCase()
    return normalize(a) === normalize(b)
}

export function fontUrlFor(value: string | null): string | undefined {
    return value ? EMAIL_FONTS.find((font) => sameFont(font.value, value))?.url : undefined
}

export function fontOptions(current: string | undefined): { label: string; value: string }[] {
    if (!current) {
        return EMAIL_FONTS
    }
    return EMAIL_FONTS.some((font) => sameFont(font.value, current))
        ? EMAIL_FONTS.map((font) => (sameFont(font.value, current) ? { ...font, value: current } : font))
        : [{ label: current.split(',')[0].replace(/['"]/g, ''), value: current }, ...EMAIL_FONTS]
}

export const SECTION_PADDING: EmailSides = { top: 24, right: 24, bottom: 24, left: 24 }

export const DEFAULT_EMAIL_PAGE_STYLE: EmailPageStyle = {
    backgroundColor: '#ffffff',
    padding: 0,
    align: 'center',
    bodyBackgroundColor: '#ffffff',
    bodyWidth: 600,
    bodyPadding: { top: 24, right: 24, bottom: 24, left: 24 },
    bodyBorderRadius: 0,
    bodyBorderWidth: 0,
    bodyBorderColor: '#e5e5e5',
    fontFamily: EMAIL_FONTS[0].value,
    fontUrl: '',
    previewText: '',
    wrapFullHtml: false,
    htmlAsWritten: false,
    oldEditorStyles: false,
    textColor: '#111111',
    fontSize: 16,
    lineHeight: 150,
    linkColor: '#1d4aff',
    h1Size: 32,
    h2Size: 24,
    h3Size: 20,
    buttonBackgroundColor: '#3aaee0',
    buttonTextColor: '#ffffff',
    buttonBorderRadius: 4,
    globalCss: '',
    backgroundImage: null,
}

export interface EmailDocument {
    version: number
    doc: JSONContent
    html?: string
}

const BACKGROUND_POSITION = /^[a-z0-9 .%-]+$/i

export function safeBackgroundImage(value: unknown): EmailBackgroundImage | null {
    if (!value || typeof value !== 'object') {
        return null
    }
    const raw = value as Record<string, unknown>
    const url = typeof raw.url === 'string' ? raw.url.trim() : ''
    if (!/^https?:\/\/[^\s"'()<>\\]+$/i.test(url)) {
        return null
    }
    return {
        url,
        repeat: raw.repeat === true,
        size: raw.size === 'cover' || raw.size === 'contain' ? raw.size : 'auto',
        position:
            typeof raw.position === 'string' && BACKGROUND_POSITION.test(raw.position) ? raw.position : 'center top',
        fullWidth: raw.fullWidth !== false,
    }
}

const PAGE_COLOR = /^(#[0-9a-f]{3,8}|rgba?\([\d\s.,%]+\)|[a-z]+)$/i

function pageValue(key: keyof EmailPageStyle, value: unknown): unknown {
    const fallback = DEFAULT_EMAIL_PAGE_STYLE[key]
    if (typeof fallback === 'number') {
        const number = typeof value === 'string' && value.trim() !== '' ? Number(value) : value
        return typeof number === 'number' && Number.isFinite(number) ? number : fallback
    }
    if (typeof fallback === 'boolean') {
        return typeof value === 'boolean' ? value : fallback
    }
    if (key === 'backgroundImage') {
        return safeBackgroundImage(value)
    }
    if (key === 'bodyPadding') {
        const sides = (value ?? {}) as Record<string, unknown>
        const defaults = DEFAULT_EMAIL_PAGE_STYLE.bodyPadding
        const side = (name: keyof EmailSides): number =>
            typeof sides[name] === 'number' && Number.isFinite(sides[name]) ? (sides[name] as number) : defaults[name]
        return value && typeof value === 'object'
            ? { top: side('top'), right: side('right'), bottom: side('bottom'), left: side('left') }
            : fallback
    }
    if (typeof value !== 'string') {
        return fallback
    }
    if (key.endsWith('Color')) {
        return PAGE_COLOR.test(value.trim()) ? value.trim() : fallback
    }
    if (key === 'align') {
        return value === 'left' || value === 'center' || value === 'right' ? value : fallback
    }
    if (key === 'fontFamily') {
        return value.replace(/[;"<>{}()\\]/g, '')
    }
    if (key === 'fontUrl') {
        return /^https:\/\/[^\s"'()<>]+$/i.test(value) ? value : ''
    }
    return value
}

export function resolvePageStyle(page: Partial<EmailPageStyle> | null | undefined): EmailPageStyle {
    const resolved = { ...DEFAULT_EMAIL_PAGE_STYLE } as Record<string, unknown>
    for (const key of Object.keys(DEFAULT_EMAIL_PAGE_STYLE) as (keyof EmailPageStyle)[]) {
        if (page && key in page) {
            resolved[key] = pageValue(key, page[key])
        }
    }
    return resolved as unknown as EmailPageStyle
}

export function emptyEmailDoc(): JSONContent {
    return { type: 'doc', attrs: { page: {} }, content: [{ type: 'paragraph' }] }
}

export function starterEmailDoc(): JSONContent {
    return {
        type: 'doc',
        attrs: { page: {} },
        content: [
            { type: 'paragraph', content: [{ type: 'text', text: 'Hello from PostHog!' }] },
            {
                type: 'emailButton',
                attrs: { href: 'https://posthog.com/' },
                content: [{ type: 'text', text: 'Learn more' }],
            },
        ],
    }
}

function isEmptyParagraph(node: JSONContent): boolean {
    return node.type === 'paragraph' && !node.content?.length
}

export function isEmailDocEmpty(doc: JSONContent): boolean {
    return (doc.content ?? []).every(isEmptyParagraph)
}

export function hasSection(node: JSONContent): boolean {
    return node.type === 'emailSection' || (node.content ?? []).some(hasSection)
}

export function emailFontUrls(doc: JSONContent): string[] {
    const urls = new Set<string>()
    const visit = (node: JSONContent): void => {
        const url = node.attrs?.emailStyle?.fontUrl
        if (url) {
            urls.add(url)
        }
        node.content?.forEach(visit)
    }
    const pageUrl = doc.attrs?.page?.fontUrl
    if (pageUrl) {
        urls.add(pageUrl)
    }
    visit(doc)
    return [...urls].filter((url) => /^https:\/\//i.test(url))
}

type DesignLike = Record<string, any> | null | undefined

export function withoutEmailDocument<T extends DesignLike>(design: T): T {
    if (!design || !(EMAIL_DOCUMENT_DESIGN_KEY in design)) {
        return design
    }
    const { [EMAIL_DOCUMENT_DESIGN_KEY]: _document, ...rest } = design
    return rest as T
}

function wrappedHtmlOf(design: DesignLike): string | undefined {
    const html = design?.body?.rows?.[0]?.columns?.[0]?.contents?.[0]?.values?.html
    return typeof html === 'string' ? html : undefined
}

export function emailDocumentFromValue(value: { html?: string | null; design?: DesignLike } | null | undefined): {
    document: EmailDocument | null
    stale: boolean
} {
    const candidate = value?.design?.[EMAIL_DOCUMENT_DESIGN_KEY]
    if (
        !candidate ||
        typeof candidate !== 'object' ||
        ![EMAIL_DOCUMENT_VERSION, EMAIL_DOCUMENT_SECTION_VERSION].includes(candidate.version) ||
        !candidate.doc
    ) {
        return { document: null, stale: false }
    }
    const savedHtml = typeof candidate.html === 'string' ? candidate.html : wrappedHtmlOf(value?.design)
    if (value?.html && savedHtml !== value.html) {
        return { document: null, stale: true }
    }
    return { document: candidate as EmailDocument, stale: false }
}

export function keepsOwnPlainText(design: DesignLike): boolean {
    return design?.[EMAIL_DOCUMENT_DESIGN_KEY]?.doc?.attrs?.ownPlainText === true
}

export function isBlankEmail(value: { html?: string | null; design?: DesignLike } | null | undefined): boolean {
    return !value?.html && !value?.design
}
