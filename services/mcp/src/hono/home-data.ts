import type { Tool as McpTool } from '@modelcontextprotocol/sdk/types.js'
import { z } from 'zod'

import type { Schemas } from '@/api/generated'
import { withUiApp } from '@/resources/ui-apps'
import { type Context, POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY, type ZodObjectAny } from '@/tools/types'
import { HOME_DATA_TOOL_NAME, type HomePartRequest, type HomePartResult } from '@/ui-apps/apps/home-data'

import { loadBriefing } from './home-briefing'
import { loadDashboard, loadDashboardList, loadTile } from './home-dashboards'
import {
    captureHomeError,
    homePartError,
    type HomeProject,
    isAccessDenied,
    projectApiPath,
    recover,
    startDeadline,
} from './home-data-api'
import { loadEvents } from './home-events'
import { toMcpInputSchema } from './tool-catalog'

export const HOME_DATA_TOOL_DESCRIPTION =
    'The PostHog home page calls this tool to load its sections: the briefing, recent events, the dashboard list, a dashboard, and a dashboard tile.'

const HOME_DATA_TOOL_TITLE = 'PostHog home sections'
const HOME_DATA_TOOL_ANNOTATIONS = {
    destructiveHint: false,
    idempotentHint: true,
    openWorldHint: true,
    readOnlyHint: true,
} as const

const PROJECT_BUDGET_MS = 5 * 1000
// The page polls these parts. Their own requests fail for a project the user can't open, so they skip the project read.
const POLLED_PARTS = new Set<HomeDataArgs['part']>(['events', 'tile'])

const CANNOT_OPEN_PROJECT_MESSAGE = "PostHog can't open this project. It doesn't exist, or you don't have access to it."
const FAILED_MESSAGES: Record<HomePartRequest['part'], string> = {
    briefing: "PostHog couldn't load the briefing.",
    events: "PostHog couldn't load recent events.",
    dashboards: "PostHog couldn't load your dashboards.",
    dashboard: "PostHog couldn't load this dashboard.",
    tile: "PostHog couldn't load this insight.",
}

const projectId = z.number().int().positive().describe('ID of the PostHog project the section belongs to.')
const dashboardId = z.number().int().positive()
const timestamp = z
    .string()
    .max(64)
    .refine((value) => !Number.isNaN(Date.parse(value)), 'Expected a timestamp.')

// Each `part` is a one-value enum and not a literal, so the advertised input schema lists every part.
export const HOME_DATA_SCHEMA = z.discriminatedUnion('part', [
    z.object({
        part: z.enum(['briefing']),
        project_id: projectId,
        days: z.union([z.literal(7), z.literal(30)]),
    }),
    z.object({
        part: z.enum(['events']),
        project_id: projectId,
        after: timestamp.nullable(),
    }),
    z.object({
        part: z.enum(['dashboards']),
        project_id: projectId,
    }),
    z.object({
        part: z.enum(['dashboard']),
        project_id: projectId,
        dashboard_id: dashboardId.nullable(),
    }),
    z.object({
        part: z.enum(['tile']),
        project_id: projectId,
        dashboard_id: dashboardId,
        insight_id: z.number().int().positive(),
        mode: z.enum(['fill', 'poll', 'force']),
        // A page built before `query_id` existed leaves it out.
        query_id: z
            .string()
            .max(200)
            .regex(/^[\w-]*$/, 'Expected a query ID.')
            .nullable()
            .optional()
            .transform((value) => value || null),
        refreshed_after: timestamp
            .nullable()
            .optional()
            .transform((value) => value || null),
    }),
])

export type HomeDataArgs = z.output<typeof HOME_DATA_SCHEMA>

type ProjectAccess = { state: 'open'; project: HomeProject } | { state: 'denied' } | { state: 'unknown' }

type HomeDataToolResult = HomePartResult & { [POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY]: string }

interface HomeDataToolDefinition {
    name: string
    schema: ZodObjectAny
    handler: (context: Context, args: unknown) => Promise<HomeDataToolResult>
    _meta?: { ui: { resourceUri: string } }
}

export function buildHomeDataToolEntry(): McpTool {
    return {
        name: HOME_DATA_TOOL_NAME,
        title: HOME_DATA_TOOL_TITLE,
        description: HOME_DATA_TOOL_DESCRIPTION,
        inputSchema: toMcpInputSchema(HOME_DATA_SCHEMA),
        annotations: { ...HOME_DATA_TOOL_ANNOTATIONS },
        _meta: {
            ui: { visibility: ['app'] },
            'openai/widgetAccessible': true,
            'openai/visibility': 'private',
        },
    }
}

// `buildToolResultPayload` sets `structuredContent` only for a tool that has a UI resource, and the page reads each
// section from `structuredContent`. The tools/list entry has no resource, because no host renders this tool.
export function createHomeDataTool(): HomeDataToolDefinition {
    return withUiApp<HomeDataToolDefinition>('home', {
        name: HOME_DATA_TOOL_NAME,
        schema: HOME_DATA_SCHEMA,
        handler: async (context, args) => {
            const result = await runHomeData(context, HOME_DATA_SCHEMA.parse(args))
            return { ...result, [POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY]: homeDataText(result) }
        },
    })
}

export async function runHomeData(context: Context, request: HomeDataArgs): Promise<HomePartResult> {
    const failed = recover(context, request.part, homePartError(request.part, FAILED_MESSAGES[request.part]))
    if (POLLED_PARTS.has(request.part)) {
        return loadPart(context, request, Promise.resolve(null)).catch(failed)
    }
    const access = readProjectAccess(context, request)
    const project = access.then((result) => (result.state === 'open' ? result.project : null))
    const [{ state }, result] = await Promise.all([access, loadPart(context, request, project).catch(failed)])
    return state === 'denied' ? homePartError(request.part, CANNOT_OPEN_PROJECT_MESSAGE) : result
}

function loadPart(
    context: Context,
    request: HomeDataArgs,
    project: Promise<HomeProject | null>
): Promise<HomePartResult> {
    switch (request.part) {
        case 'briefing':
            return loadBriefing(context, request, project)
        case 'events':
            return loadEvents(context, request)
        case 'dashboards':
            return loadDashboardList(context, request.project_id)
        case 'dashboard':
            return loadDashboard(context, request, project)
        case 'tile':
            return loadTile(context, request)
    }
}

async function readProjectAccess(
    context: Context,
    { part, project_id }: Pick<HomeDataArgs, 'part' | 'project_id'>
): Promise<ProjectAccess> {
    const deadline = startDeadline(PROJECT_BUDGET_MS)
    try {
        const project = await context.api.request<Schemas.ProjectBackwardCompat>({
            method: 'GET',
            path: projectApiPath(project_id, ''),
            timeoutMs: PROJECT_BUDGET_MS,
            signal: deadline.signal,
        })
        return { state: 'open', project }
    } catch (error) {
        if (isAccessDenied(error) && !deadline.expired()) {
            return { state: 'denied' }
        }
        captureHomeError(context, part, error)
        return { state: 'unknown' }
    } finally {
        deadline.clear()
    }
}

// Only the page calls this tool, so the text names the section and leaves out the data it shows.
function homeDataText(result: HomePartResult): string {
    return result.state === 'error'
        ? `PostHog home couldn't load the ${result.part} section: ${result.message}`
        : `PostHog home loaded the ${result.part} section.`
}
