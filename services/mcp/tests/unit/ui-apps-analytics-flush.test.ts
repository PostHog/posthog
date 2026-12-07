import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const ANALYTICS_HOST = 'https://analytics.example.com'

interface Page {
    analytics: typeof import('@/ui-apps/analytics/posthog')
    window: EventTarget
    document: EventTarget & { visibilityState: DocumentVisibilityState }
}

interface SentBatch {
    keepalive: boolean
    links: Array<string | undefined>
}

interface BatchBody {
    batch: Array<{ distinct_id: string; properties: { url?: string } }>
}

const originStorage = new Map<string, string>()
const localStorage = {
    getItem: (key: string): string | null => originStorage.get(key) ?? null,
    setItem: (key: string, value: string): void => void originStorage.set(key, value),
    removeItem: (key: string): void => void originStorage.delete(key),
    clear: (): void => originStorage.clear(),
}

let requests: Array<{ url: string; init: RequestInit }> = []

function fetchFromRemovedIframe(url: string, init: RequestInit): Promise<Response> {
    requests.push({ url, init })
    return new Promise(() => {})
}

function fetchRefusingKeepalive(url: string, init: RequestInit): Promise<Response> {
    if (!init.keepalive) {
        return fetchFromRemovedIframe(url, init)
    }
    requests.push({ url, init })
    return Promise.reject(new TypeError('Failed to fetch'))
}

beforeEach(() => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] })
    originStorage.clear()
    requests = []
    vi.stubGlobal('__POSTHOG_UI_APPS_TOKEN__', 'phc_test_token')
    vi.stubGlobal('__POSTHOG_MCP_APPS_ANALYTICS_BASE_URL__', ANALYTICS_HOST)
    vi.stubGlobal('fetch', fetchFromRemovedIframe)
})

afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
})

async function openPage(): Promise<Page> {
    const page = {
        window: Object.assign(new EventTarget(), { localStorage }),
        document: Object.assign(new EventTarget(), { visibilityState: 'visible' as DocumentVisibilityState }),
    }
    vi.stubGlobal('window', page.window)
    vi.stubGlobal('document', page.document)
    vi.resetModules()
    const analytics = await import('@/ui-apps/analytics/posthog')
    analytics.initPostHog('get-started-card', '1.0.0')
    return { ...page, analytics }
}

function firePagehide(page: Page): void {
    page.window.dispatchEvent(new Event('pagehide'))
}

function hideDocument(page: Page): void {
    page.document.visibilityState = 'hidden'
    page.document.dispatchEvent(new Event('visibilitychange'))
}

async function nextTask(): Promise<void> {
    await new Promise((resolve) => setImmediate(resolve))
}

function sentBodies(): Array<{ keepalive: boolean; body: BatchBody }> {
    return requests
        .filter(({ url }) => url === `${ANALYTICS_HOST}/batch/`)
        .map(({ init }) => ({ keepalive: init.keepalive === true, body: JSON.parse(String(init.body)) as BatchBody }))
}

function sentBatches(): SentBatch[] {
    return sentBodies().map(({ keepalive, body }) => ({
        keepalive,
        links: body.batch.map(({ properties }) => properties.url),
    }))
}

function sentDistinctIds(): string[] {
    return sentBodies().flatMap(({ body }) => body.batch.map(({ distinct_id }) => distinct_id))
}

describe('ui-apps posthog analytics flush', () => {
    it.each([
        { trigger: 'pagehide', hide: firePagehide },
        { trigger: 'visibilitychange to hidden', hide: hideDocument },
    ])('sends queued events in a keepalive request before the next task on $trigger', async ({ hide }) => {
        const page = await openPage()
        page.analytics.captureLinkOpened('https://example.com/docs')

        hide(page)
        await nextTask()

        expect(sentBatches()).toEqual([{ keepalive: true, links: ['https://example.com/docs'] }])
    })

    it('sends the batch again as an ordinary request when the browser refuses keepalive', async () => {
        vi.stubGlobal('fetch', fetchRefusingKeepalive)
        const page = await openPage()
        page.analytics.captureLinkOpened('https://example.com/docs')

        firePagehide(page)
        await nextTask()

        expect(sentBatches()).toEqual([
            { keepalive: true, links: ['https://example.com/docs'] },
            { keepalive: false, links: ['https://example.com/docs'] },
        ])
    })

    it('keeps the distinct id but not the queue for the next app on the same origin', async () => {
        const first = await openPage()
        first.analytics.captureLinkOpened('https://example.com/first')
        firePagehide(first)
        await nextTask()

        const second = await openPage()
        second.analytics.captureLinkOpened('https://example.com/second')
        firePagehide(second)
        await nextTask()

        expect(sentBatches().map(({ links }) => links)).toEqual([
            ['https://example.com/first'],
            ['https://example.com/second'],
        ])
        expect(new Set(sentDistinctIds()).size).toBe(1)
    })
})
