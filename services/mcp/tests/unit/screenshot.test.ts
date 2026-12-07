import { afterEach, describe, expect, it, vi } from 'vitest'

import { ApiClient } from '@/api/client'
import { handleToolError, MCPToolResultError } from '@/lib/errors'
import screenshot from '@/tools/screenshot/screenshot'
import { toolResultImages } from '@/tools/tool-utils'
import type { Context } from '@/tools/types'

type Request = { method: string; path: string; query?: Record<string, unknown>; body?: Record<string, unknown> }

function band(index: number, height: number): { bytes: Uint8Array; headers: Headers } {
    return {
        bytes: new Uint8Array([137, 80, 78, 71, index]),
        headers: new Headers({ 'X-PostHog-Image-Width': '1568', 'X-PostHog-Image-Height': String(height) }),
    }
}

function makeContext(
    height: number,
    exportResponses: Record<string, unknown>[]
): {
    context: Context
    request: ReturnType<typeof vi.fn>
} {
    const responses = [...exportResponses]
    const request = vi.fn(async (opts: Request) => {
        if (opts.path.endsWith('/content/')) {
            return band(Math.floor(Number(opts.query?.crop_top) / 1100), height)
        }
        if (opts.path.includes('/insights/')) {
            return { id: 42, short_id: 'AaVQ8Ijw' }
        }
        return responses.shift()
    })
    const context = {
        stateManager: { getProjectId: async () => '7' },
        api: { request, getProjectBaseUrl: (projectId: string) => `https://app.example.com/project/${projectId}` },
    } as unknown as Context
    return { context, request }
}

vi.mock('@/lib/posthog', () => ({
    getPostHogClient: () => ({ captureException: vi.fn() }),
}))

describe('screenshot', () => {
    afterEach(() => {
        vi.useRealTimers()
        vi.unstubAllGlobals()
    })

    it('names the read scope that the API refused in the tool error', async () => {
        vi.stubGlobal(
            'fetch',
            vi.fn().mockResolvedValue(
                new Response(
                    JSON.stringify({
                        type: 'authentication_error',
                        code: 'permission_denied',
                        detail: "API key missing required scope 'dashboard:read'",
                        attr: null,
                    }),
                    { status: 403, headers: { 'Content-Type': 'application/json' } }
                )
            )
        )
        const context = {
            stateManager: { getProjectId: async () => '7' },
            api: new ApiClient({ apiToken: 'phx_test', baseUrl: 'https://us.posthog.com' }),
        } as unknown as Context

        const error = await screenshot()
            .handler(context, { type: 'dashboard', id: 12 })
            .catch((e: unknown) => e)
        const result = handleToolError(error, 'screenshot')

        expect(result.isError).toBe(true)
        expect((result.content as Array<{ text: string }>)[0]?.text).toContain(
            "Missing PostHog API scope: 'dashboard:read'"
        )
    })

    it.each([
        {
            params: { type: 'dashboard' as const, id: 12 },
            height: 3200,
            exportTarget: { dashboard: 12 },
            bands: [
                [0, 1500],
                [1400, 1800],
            ],
            summary:
                'Rendered dashboard 12 at 1568 x 3200 px, as 2 images that run from top to bottom and overlap by 100 px.',
            url: 'https://app.example.com/project/7/dashboard/12',
        },
        {
            params: { type: 'insight' as const, id: 'AaVQ8Ijw' },
            height: 5000,
            exportTarget: { insight: 42 },
            bands: [
                [0, 1500],
                [1400, 1267],
                [2567, 1267],
                [3734, 1267],
            ],
            summary:
                'Rendered insight AaVQ8Ijw at 1568 x 5000 px, as 4 images that run from top to bottom and overlap by 100 px. The render stops at 5000 px, so anything below that is not shown.',
            url: 'https://app.example.com/project/7/insights/AaVQ8Ijw',
        },
    ])(
        'renders a $params.type and returns its bands as images',
        async ({ params, height, exportTarget, bands, summary, url }) => {
            const { context, request } = makeContext(height, [{ id: 5, has_content: true, exception: null }])

            const result = await screenshot().handler(context, params)

            const exportCall = request.mock.calls.find(([opts]) => opts.method === 'POST')![0]
            expect(exportCall.path).toBe('/api/projects/7/exports/')
            expect(exportCall.body).toMatchObject({
                ...exportTarget,
                export_format: 'image/png',
                export_context: { image_size: { width: 1568 } },
            })
            const crops = request.mock.calls
                .filter(([opts]) => opts.path === '/api/projects/7/exports/5/content/')
                .map(([opts]) => [opts.query?.crop_top, opts.query?.crop_height])
            expect(crops.sort((a, b) => Number(a[0]) - Number(b[0]))).toEqual(bands)
            expect([result.summary, result._posthogUrl]).toEqual([summary, url])
            expect(toolResultImages(result).map((image) => Buffer.from(image.data, 'base64')[4])).toEqual(
                crops.map((_, i) => i)
            )
        }
    )

    it('reports a render that fails while it polls as a tool error and fetches no image', async () => {
        vi.useFakeTimers()
        const { context, request } = makeContext(1000, [
            { id: 5, has_content: false, exception: null },
            { id: 5, has_content: false, exception: 'Timed out waiting for the page' },
        ])

        const outcome = screenshot()
            .handler(context, { type: 'dashboard', id: 12 })
            .catch((error: unknown) => error)
        await vi.advanceTimersByTimeAsync(2000)

        expect(await outcome).toEqual(
            new MCPToolResultError(
                'The screenshot of dashboard 12 could not be rendered. Open it in PostHog to check that it loads, then try again.',
                'api_5xx'
            )
        )

        expect(request.mock.calls.map(([opts]) => `${opts.method} ${opts.path}`)).toEqual([
            'POST /api/projects/7/exports/',
            'GET /api/projects/7/exports/5/',
        ])
    })

    it('names the export in the error when the render outlasts the wait', async () => {
        vi.useFakeTimers()
        const { context } = makeContext(1000, Array(60).fill({ id: 5, has_content: false, exception: null }))

        const outcome = screenshot()
            .handler(context, { type: 'dashboard', id: 12 })
            .catch((error: unknown) => error)
        await vi.advanceTimersByTimeAsync(102_000)

        expect(await outcome).toEqual(
            new MCPToolResultError(
                'The screenshot of dashboard 12 is still rendering. Call again with `export_id` 5 to wait for it.',
                'timeout'
            )
        )
    })

    it('waits for the render that `export_id` names and starts no new one', async () => {
        vi.useFakeTimers()
        const pending = { id: 5, export_format: 'image/png', dashboard: 12, has_content: false, exception: null }
        const { context, request } = makeContext(1000, [pending, { ...pending, has_content: true }])

        const outcome = screenshot().handler(context, { type: 'dashboard', id: 12, export_id: 5 })
        await vi.advanceTimersByTimeAsync(2000)

        expect(toolResultImages(await outcome)).toHaveLength(1)
        expect(request.mock.calls.map(([opts]) => `${opts.method} ${opts.path}`)).toEqual([
            'GET /api/projects/7/exports/5/',
            'GET /api/projects/7/exports/5/',
            'GET /api/projects/7/exports/5/content/',
        ])
    })

    it.each([
        { name: 'another dashboard', asset: { export_format: 'image/png', dashboard: 13 } },
        { name: 'another format', asset: { export_format: 'application/pdf', dashboard: 12 } },
    ])('refuses an `export_id` of $name and fetches no image', async ({ asset }) => {
        const { context, request } = makeContext(1000, [{ id: 5, has_content: true, exception: null, ...asset }])

        const error = await screenshot()
            .handler(context, { type: 'dashboard', id: 12, export_id: 5 })
            .catch((e: unknown) => e)

        expect(error).toEqual(
            new MCPToolResultError(
                'Export 5 is not a screenshot of dashboard 12. Call again without `export_id` to start a new render.',
                'validation'
            )
        )
        expect(request).toHaveBeenCalledTimes(1)
    })
})
