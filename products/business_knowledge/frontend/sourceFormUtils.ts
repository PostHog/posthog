import type { RefreshIntervalValue, UpdateSourcePayload } from './api'
import type { KnowledgeSourceApi } from './generated/api.schemas'

export type KnowledgeSource = KnowledgeSourceApi
export type CrawlMode = 'single' | 'sitemap' | 'same_origin' | 'github_repo' | 'notion'

export interface TextSourceFormValues {
    name: string
    text: string
    always_include: boolean
}

export interface UrlSourceFormValues {
    name: string
    url: string
    crawl_mode: CrawlMode
    // Comma/newline-separated globs — split server-side. Keeping the form
    // state as a plain string is much easier than a list-of-inputs widget.
    include_globs: string
    exclude_globs: string
    max_pages: number
    max_depth: number
    // Background auto-refresh cadence, sent on both create and edit.
    refresh_interval: RefreshIntervalValue
    always_include: boolean
}

export interface NotionSourceFormValues {
    name: string
    notion_token: string
    max_pages: number
    refresh_interval: RefreshIntervalValue
    always_include: boolean
}

export const MAX_TEXT_BYTES = 1_000_000

// Keep in step with DEFAULT_MAX_PAGES and MAX_URLS_PER_SOURCE.
export const DEFAULT_MAX_PAGES = 200
export const MAX_PAGES_PER_SOURCE = 5000
// Keep in step with NOTION_MAX_PAGES.
export const NOTION_MAX_PAGES = 1000

export const DEFAULT_NOTION_SOURCE_FORM: NotionSourceFormValues = {
    name: '',
    notion_token: '',
    max_pages: DEFAULT_MAX_PAGES,
    refresh_interval: '24h',
    always_include: false,
}

export function isNotionSource(source: Pick<KnowledgeSource, 'source_type' | 'crawl_mode'>): boolean {
    return source.source_type === 'url' && source.crawl_mode === 'notion'
}

function maxPagesError(maxPages: number, cap: number): string | undefined {
    return maxPages < 1 || maxPages > cap ? `Max pages must be between 1 and ${cap}` : undefined
}

export function validateNotion({ name, notion_token, max_pages }: NotionSourceFormValues): {
    name: string | undefined
    notion_token: string | undefined
    max_pages: string | undefined
} {
    return {
        name: !name.trim() ? 'Give the source a short name' : undefined,
        notion_token: !notion_token.trim() ? 'Paste the integration token from Notion' : undefined,
        max_pages: maxPagesError(max_pages, NOTION_MAX_PAGES),
    }
}

export const DEFAULT_URL_SOURCE_FORM: UrlSourceFormValues = {
    name: '',
    url: '',
    crawl_mode: 'single',
    include_globs: '',
    exclude_globs: '',
    max_pages: DEFAULT_MAX_PAGES,
    max_depth: 2,
    refresh_interval: 'manual',
    always_include: false,
}

export function validateText({ name, text }: TextSourceFormValues): {
    name: string | undefined
    text: string | undefined
} {
    return {
        name: !name.trim() ? 'Give the source a short name' : undefined,
        text: !text.trim()
            ? 'Paste some content'
            : new Blob([text]).size > MAX_TEXT_BYTES
              ? 'Text exceeds the 1 MB cap. Split it into smaller sources'
              : undefined,
    }
}

export function validateUrl({ name, url, max_pages, crawl_mode }: UrlSourceFormValues): {
    name: string | undefined
    url: string | undefined
    max_pages: string | undefined
} {
    let urlError: string | undefined
    if (!url.trim()) {
        urlError = 'Paste a public HTTPS URL'
    } else {
        try {
            const parsed = new URL(url)
            if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
                urlError = 'Only http(s) URLs are allowed'
            }
        } catch {
            urlError = 'Not a valid URL'
        }
    }
    return {
        name: !name.trim() ? 'Give the source a short name' : undefined,
        url: urlError,
        max_pages: maxPagesError(max_pages, crawl_mode === 'notion' ? NOTION_MAX_PAGES : MAX_PAGES_PER_SOURCE),
    }
}

export function updateUrlSourcePayload(values: UrlSourceFormValues): UpdateSourcePayload {
    const shared = {
        name: values.name,
        refresh_interval: values.refresh_interval,
        always_include: values.always_include,
    }
    if (values.crawl_mode === 'notion') {
        // The API rejects a URL or mode change on a Notion source, so the payload leaves both out.
        return { ...shared, max_pages: values.max_pages }
    }
    const includeGlobs = splitGlobs(values.include_globs)
    return {
        ...shared,
        url: values.url,
        crawl_mode: values.crawl_mode,
        ...(values.crawl_mode !== 'single' && {
            ...(includeGlobs.length > 0 && { include_globs: includeGlobs }),
            exclude_globs: splitGlobs(values.exclude_globs),
            max_pages: values.max_pages,
            max_depth: values.max_depth,
        }),
    }
}

export function fileNameWithoutExtension(file: File): string {
    return file.name.replace(/\.[^.]+$/, '')
}

export function formatFileSize(bytes: number): string {
    if (bytes < 1024) {
        return `${bytes} B`
    }
    if (bytes < 1024 * 1024) {
        return `${Math.round(bytes / 1024)} KB`
    }
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

export function splitGlobs(raw: string): string[] {
    return raw
        .split(/[\n,]/)
        .map((s) => s.trim())
        .filter(Boolean)
}

export function editUrlSourceValuesFromSource(source: KnowledgeSource): UrlSourceFormValues {
    const cfg = (source.crawl_config || {}) as {
        include_globs?: string[]
        exclude_globs?: string[]
        max_pages?: number
        max_depth?: number
    }
    return {
        name: source.name,
        url: source.source_url,
        crawl_mode: (source.crawl_mode || 'single') as CrawlMode,
        include_globs: (cfg.include_globs || []).join('\n'),
        exclude_globs: (cfg.exclude_globs || []).join('\n'),
        max_pages: cfg.max_pages ?? DEFAULT_MAX_PAGES,
        max_depth: cfg.max_depth ?? 2,
        refresh_interval: (source.refresh_interval || 'manual') as RefreshIntervalValue,
        always_include: source.always_include ?? false,
    }
}
