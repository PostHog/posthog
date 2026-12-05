import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const ANALYTICS_HOST = 'https://analytics.example.com'
const TWO_BYTE_CHARACTER = 'é'

interface Page {
    analytics: typeof import('@/ui-apps/analytics/posthog')
    window: EventTarget
    document: EventTarget & { visibilityState: DocumentVisibilityState }
}

interface SentBatch {
    keepalive: boolean | undefined
    links: Array<string | undefined>
}

interface BatchBody {
    batch: Array<{ properties: { url?: string } }>
}

const originStorage = new Map<string, string>()
const localStorage = {
    getItem: (key: string): string | null => originStorage.get(key) ?? null,
    setItem: (key: string, value: string): void => void originStorage.set(key, value),
    removeItem: (key: string): void => void originStorage.delete(key),
    clear: (): void => originStorage.clear(),
}

let requests: Array<{ url: string; init: RequestInit }> = []

beforeEach(() => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] })
    originStorage.clear()
    requests = []
    vi.stubGlobal('__POSTHOG_UI_APPS_TOKEN__', 'phc_test_token')
    vi.stubGlobal('__POSTHOG_MCP_APPS_ANALYTICS_BASE_URL__', ANALYTICS_HOST)
    // The host has removed the iframe, so no response arrives.
    vi.stubGlobal('fetch', (url: string, init: RequestInit): Promise<Response> => {
        requests.push({ url, init })
        return new Promise(() => {})
    })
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

function sentBatches(): SentBatch[] {
    return requests
        .filter(({ url }) => url === `${ANALYTICS_HOST}/batch/`)
        .map(({ init }) => ({
            keepalive: init.keepalive,
            links: (JSON.parse(String(init.body)) as BatchBody).batch.map(({ properties }) => properties.url),
        }))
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

    it('sends a batch over 64 KiB of UTF-8 as an ordinary request', async () => {
        const page = await openPage()
        const link = `https://example.com/${TWO_BYTE_CHARACTER.repeat(40 * 1024)}`
        page.analytics.captureLinkOpened(link)

        firePagehide(page)
        await nextTask()

        expect(sentBatches()).toEqual([{ keepalive: false, links: [link] }])
    })

    it('does not send a batch again from the next app on the same origin', async () => {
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
    })
})
