import { z } from 'zod'

import type { ApiBytesResponse } from '@/api/client'
import { MCPToolResultError } from '@/lib/errors'
import { normalizeParamAliases } from '@/tools/cast-helpers'
import { withImages, withPostHogUrl, type WithImages, type WithPostHogUrl } from '@/tools/tool-utils'
import type { Context, ToolBase, ToolResultImage } from '@/tools/types'

// Vision models downscale an image whose long edge is past about this size, and a set width makes the
// exporter render at device scale 1 instead of 2.
export const RENDER_WIDTH = 1568
export const BAND_HEIGHT = 1500
export const RENDER_MAX_HEIGHT = 5000
export const MAX_BANDS = 4
// A last band shorter than this joins the bands above it, so the model is not sent a sliver.
export const BAND_SLACK = 300
// Each band after the first repeats the last rows of the band above, so a line cut at a boundary is whole in one image.
export const BAND_OVERLAP = 100
const POLL_INTERVAL_MS = 2000
// Past the render worker's own 90 s timeout, so a slow render ends in its own `exception`.
const RENDER_DEADLINE_MS = 100_000
const EXPORT_TTL_MS = 60 * 60 * 1000
const EXPORT_FORMAT = 'image/png'

type Target = {
    label: string
    exportBody: { dashboard: number } | { insight: number }
    appPath: string
}

const TARGETS = {
    dashboard: async (_context: Context, _projectId: string, id: number | string): Promise<Target> => {
        const dashboardId = Number(id)
        if (!Number.isInteger(dashboardId) || dashboardId <= 0) {
            throw new MCPToolResultError('A dashboard `id` must be its numeric id.', 'validation')
        }
        return {
            label: `dashboard ${dashboardId}`,
            exportBody: { dashboard: dashboardId },
            appPath: `/dashboard/${dashboardId}`,
        }
    },
    insight: async (context: Context, projectId: string, id: number | string): Promise<Target> => {
        const insight = await context.api.request<{ id: number; short_id: string }>({
            method: 'GET',
            path: `/api/projects/${projectId}/insights/${encodeURIComponent(String(id))}/`,
            query: { basic: true },
        })
        return {
            label: `insight ${insight.short_id}`,
            exportBody: { insight: insight.id },
            appPath: `/insights/${insight.short_id}`,
        }
    },
} satisfies Record<string, (context: Context, projectId: string, id: number | string) => Promise<Target>>

const schema = z.preprocess(
    normalizeParamAliases({
        id: ['dashboard_id', 'dashboardId', 'insight_id', 'insightId', 'short_id', 'shortId'],
    }),
    z.object({
        type: z
            .enum(Object.keys(TARGETS) as [keyof typeof TARGETS, ...(keyof typeof TARGETS)[]])
            .describe('What to render.'),
        id: z
            .union([z.number().int().positive(), z.string().min(1)])
            .describe('Numeric id of the dashboard, or numeric id or 8-character `short_id` of the insight.'),
        export_id: z
            .number()
            .int()
            .positive()
            .optional()
            .describe(
                'The `export_id` from a "still rendering" error. Pass it with the same `type` and `id` to wait for that render and not start a new one.'
            ),
    })
)

type Params = z.infer<typeof schema>

type Result = WithImages<WithPostHogUrl<{ summary: string }>>

type ExportedAsset = {
    id: number
    has_content: boolean
    exception: string | null
    export_format?: string
    dashboard?: number | null
    insight?: number | null
}

function startExport(context: Context, projectId: string, target: Target): Promise<ExportedAsset> {
    return context.api.request<ExportedAsset>({
        method: 'POST',
        path: `/api/projects/${projectId}/exports/`,
        body: {
            ...target.exportBody,
            export_format: EXPORT_FORMAT,
            export_context: { image_size: { width: RENDER_WIDTH } },
            expires_after: new Date(Date.now() + EXPORT_TTL_MS).toISOString(),
        },
    })
}

async function findExport(
    context: Context,
    projectId: string,
    target: Target,
    exportId: number
): Promise<ExportedAsset> {
    const asset = await context.api.request<ExportedAsset>({
        method: 'GET',
        path: `/api/projects/${projectId}/exports/${exportId}/`,
    })
    const [field, id] = Object.entries(target.exportBody)[0] as ['dashboard' | 'insight', number]
    if (asset.export_format !== EXPORT_FORMAT || asset[field] !== id) {
        throw new MCPToolResultError(
            `Export ${exportId} is not a screenshot of ${target.label}. Call again without \`export_id\` to start a new render.`,
            'validation'
        )
    }
    return asset
}

async function renderExport(context: Context, projectId: string, target: Target, exportId?: number): Promise<number> {
    const deadline = Date.now() + RENDER_DEADLINE_MS
    let asset = exportId
        ? await findExport(context, projectId, target, exportId)
        : await startExport(context, projectId, target)
    while (!asset.has_content && !asset.exception) {
        if (Date.now() >= deadline) {
            throw new MCPToolResultError(
                `The screenshot of ${target.label} is still rendering. Call again with \`export_id\` ${asset.id} to wait for it.`,
                'timeout'
            )
        }
        await new Promise((resolve) => setTimeout(resolve, POLL_INTERVAL_MS))
        asset = await context.api.request<ExportedAsset>({
            method: 'GET',
            path: `/api/projects/${projectId}/exports/${asset.id}/`,
        })
    }
    if (asset.exception) {
        throw new MCPToolResultError(
            `The screenshot of ${target.label} could not be rendered. Open it in PostHog to check that it loads, then try again.`,
            'api_5xx'
        )
    }
    return asset.id
}

function fetchBand(
    context: Context,
    projectId: string,
    assetId: number,
    top: number,
    height: number
): Promise<ApiBytesResponse> {
    return context.api.request<ApiBytesResponse>({
        method: 'GET',
        path: `/api/projects/${projectId}/exports/${assetId}/content/`,
        query: { crop_top: top, crop_height: height },
        responseType: 'bytes',
    })
}

function toImage({ bytes }: ApiBytesResponse): ToolResultImage {
    return { data: Buffer.from(bytes).toString('base64'), mimeType: 'image/png' }
}

const screenshot = (): ToolBase<typeof schema, Result> => ({
    name: 'screenshot',
    schema,
    handler: async (context: Context, params: Params) => {
        const projectId = encodeURIComponent(await context.stateManager.getProjectId())
        const target = await TARGETS[params.type](context, projectId, params.id)
        const assetId = await renderExport(context, projectId, target, params.export_id)

        const first = await fetchBand(context, projectId, assetId, 0, BAND_HEIGHT)
        const width = Number(first.headers.get('X-PostHog-Image-Width')) || RENDER_WIDTH
        const height = Number(first.headers.get('X-PostHog-Image-Height')) || BAND_HEIGHT
        const remaining = Math.max(height - BAND_HEIGHT, 0)
        const restCount =
            remaining === 0
                ? 0
                : Math.min(Math.max(Math.ceil((remaining - BAND_SLACK) / BAND_HEIGHT), 1), MAX_BANDS - 1)
        const restHeight = restCount === 0 ? 0 : Math.min(Math.ceil(remaining / restCount), BAND_HEIGHT + BAND_SLACK)
        const rest = await Promise.all(
            Array.from({ length: restCount }, (_, index) =>
                fetchBand(
                    context,
                    projectId,
                    assetId,
                    BAND_HEIGHT + index * restHeight - BAND_OVERLAP,
                    restHeight + BAND_OVERLAP
                )
            )
        )
        const images = [first, ...rest].map(toImage)

        const layout =
            images.length === 1
                ? 'as 1 image'
                : `as ${images.length} images that run from top to bottom and overlap by ${BAND_OVERLAP} px`
        const truncated =
            height >= RENDER_MAX_HEIGHT
                ? ` The render stops at ${RENDER_MAX_HEIGHT} px, so anything below that is not shown.`
                : ''
        const summary = `Rendered ${target.label} at ${width} x ${height} px, ${layout}.${truncated}`
        return withImages(await withPostHogUrl(context, { summary }, target.appPath), images)
    },
})

export default screenshot
