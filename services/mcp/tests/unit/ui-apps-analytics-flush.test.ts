import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const ANALYTICS_HOST = 'https://analytics.example.com'

interface SentRequest {
    url: string
    init: RequestInit
}

let requests: SentRequest[] = []
let pageWindow: EventTarget
let pageDocument: EventTarget & { visibilityState: DocumentVisibilityState }

beforeEach(() => {
    vi.resetModules()
    requests = []
    pageWindow = new EventTarget()
    pageDocument = Object.assign(new EventTarget(), { visibilityState: 'visible' as DocumentVisibilityState })
    vi.stubGlobal('window', pageWindow)
    vi.stubGlobal('document', pageDocument)
    vi.stubGlobal('__POSTHOG_UI_APPS_TOKEN__', 'phc_test_token')
    vi.stubGlobal('__POSTHOG_MCP_APPS_ANALYTICS_BASE_URL__', ANALYTICS_HOST)
    vi.stubGlobal('fetch', async (url: string, init: RequestInit): Promise<Response> => {
        requests.push({ url, init })
        return new Response('{}', { status: 200 })
    })
})

afterEach(() => {
    vi.unstubAllGlobals()
})

async function startApp(): Promise<typeof import('@/ui-apps/analytics/posthog')> {
    const analytics = await import('@/ui-apps/analytics/posthog')
    analytics.initPostHog('get-started-card', '1.0.0')
    return analytics
}

async function batchRequest(): Promise<SentRequest> {
    return await vi.waitFor(() => {
        const request = requests.find(({ url }) => url === `${ANALYTICS_HOST}/batch/`)
        if (!request) {
            throw new Error('no batch request sent')
        }
        return request
    })
}

function sentEvents(request: SentRequest): string[] {
    const payload = JSON.parse(String(request.init.body)) as { batch: Array<{ event: string }> }
    return payload.batch.map(({ event }) => event)
}

describe('ui-apps posthog analytics flush', () => {
    it.each([
        { trigger: 'pagehide', hidePage: (): boolean => pageWindow.dispatchEvent(new Event('pagehide')) },
        {
            trigger: 'visibilitychange to hidden',
            hidePage: (): boolean => {
                pageDocument.visibilityState = 'hidden'
                return pageDocument.dispatchEvent(new Event('visibilitychange'))
            },
        },
    ])('sends queued events in a keepalive request on $trigger', async ({ hidePage }) => {
        const { captureLinkOpened } = await startApp()
        captureLinkOpened('https://example.com/docs')

        hidePage()

        const request = await batchRequest()
        expect(request.init.keepalive).toBe(true)
        expect(sentEvents(request)).toContain('mcp_ui_app_link_opened')
    })

    it('sends a batch over the keepalive body limit as an ordinary request', async () => {
        const { captureLinkOpened } = await startApp()
        captureLinkOpened(`https://example.com/${'a'.repeat(70 * 1024)}`)

        pageWindow.dispatchEvent(new Event('pagehide'))

        const request = await batchRequest()
        expect(request.init.keepalive).toBe(false)
        expect(sentEvents(request)).toContain('mcp_ui_app_link_opened')
    })
})
