import type { Tool as McpTool } from '@modelcontextprotocol/sdk/types.js'
import { z } from 'zod'

import type { Schemas } from '@/api/generated'
import { withUiApp } from '@/resources/ui-apps'
import { type Context, POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY, type ZodObjectAny } from '@/tools/types'
import {
    HOME_BRIEFING_MAX_DAYS,
    HOME_BRIEFING_MIN_DAYS,
    HOME_DATA_TOOL_NAME,
    type HomePartRequest,
    type HomePartResult,
    type HomeRevision,
} from '@/ui-apps/apps/home-data'

import { CannotOpenProjectError, loadHome, servesHomePage } from './home'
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
import type { HomeRevisions } from './home-revision'
import type { ResolvedState } from './request-state-resolver'
import { toMcpInputSchema } from './tool-catalog'

export const HOME_DATA_TOOL_DESCRIPTION =
    "The PostHog home page calls this tool to load its project and its sections: the briefing, recent events, the dashboard list, a dashboard, and a dashboard tile. It also polls a revision that changes when a tool call changes the user's dashboards or insights."

const HOME_DATA_TOOL_TITLE = 'PostHog home sections'
const HOME_DATA_TOOL_ANNOTATIONS = {
    destructiveHint: false,
    idempotentHint: true,
    openWorldHint: true,
    readOnlyHint: true,
} as const

const PROJECT_BUDGET_MS = 5 * 1000
// The page polls these parts, so they skip the project read. Events and tiles fail on their own for a project the user
// can't open, and a revision reveals only when the user's own last write happened.
const POLLED_PARTS = new Set<HomeSectionArgs['part']>(['events', 'tile', 'revision'])

const CANNOT_OPEN_PROJECT_MESSAGE = "PostHog can't open this project. It doesn't exist, or you don't have access to it."
const FAILED_MESSAGES: Record<HomePartRequest['part'], string> = {
    home: "PostHog couldn't load this project.",
    briefing: "PostHog couldn't load the briefing.",
    events: "PostHog couldn't load recent events.",
    dashboards: "PostHog couldn't load your dashboards.",
    dashboard: "PostHog couldn't load this dashboard.",
    tile: "PostHog couldn't load this insight.",
    revision: "PostHog couldn't check for changes.",
}

const projectId = z.number().int().positive().describe('ID of the PostHog project the section belongs to.')
const dashboardId = z.number().int().positive()
const timestamp = z
    .string()
    .max(64)
    .refine((value) => !Number.isNaN(Date.parse(value)), 'Expected a timestamp.')

// Each `part` is a one-value enum and not a literal, so the advertised input schema lists every part. That schema takes
// each field from the first part that has it, so `home` comes first and its null `project_id` stays valid.
export const HOME_DATA_SCHEMA = z.discriminatedUnion('part', [
    z.object({
        part: z.enum(['home']),
        project_id: projectId.nullable(),
    }),
    z.object({
        part: z.enum(['briefing']),
        project_id: projectId,
        days: z.number().int().min(HOME_BRIEFING_MIN_DAYS).max(HOME_BRIEFING_MAX_DAYS),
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
        query_id: z
            .string()
            .max(200)
            .regex(/^[\w-]*$/, 'Expected a query ID.')
            .nullable()
            .transform((value) => value || null),
        refreshed_after: timestamp.nullable(),
    }),
    z.object({
        part: z.enum(['revision']),
        project_id: projectId,
    }),
])

export type HomeDataArgs = z.output<typeof HOME_DATA_SCHEMA>
export type HomeSectionArgs = Exclude<HomeDataArgs, { part: 'home' }>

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
export function createHomeDataTool(state: ResolvedState): HomeDataToolDefinition {
    return withUiApp<HomeDataToolDefinition>('home', {
        name: HOME_DATA_TOOL_NAME,
        schema: HOME_DATA_SCHEMA,
        handler: async (context, args) => {
            const result = await answerHomeData(context, state, HOME_DATA_SCHEMA.parse(args))
            return { ...result, [POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY]: homeDataText(result) }
        },
    })
}

async function answerHomeData(context: Context, state: ResolvedState, request: HomeDataArgs): Promise<HomePartResult> {
    if (!servesHomePage(state)) {
        return { part: request.part, state: 'unavailable' }
    }
    if (request.part === 'home') {
        return loadHomePart(context, state, request.project_id)
    }
    return runHomeData(context, request, state.homeRevisions)
}

async function loadHomePart(context: Context, state: ResolvedState, projectId: number | null): Promise<HomePartResult> {
    try {
        return { part: 'home', state: 'ready', home: await loadHome(context, state, projectId, HOME_DATA_TOOL_NAME) }
    } catch (error) {
        if (error instanceof CannotOpenProjectError) {
            return homePartError('home', CANNOT_OPEN_PROJECT_MESSAGE)
        }
        captureHomeError(context, 'home', error)
        return homePartError('home', FAILED_MESSAGES.home)
    }
}

export async function runHomeData(
    context: Context,
    request: HomeSectionArgs,
    revisions?: HomeRevisions
): Promise<HomePartResult> {
    const failed = recover(context, request.part, homePartError(request.part, FAILED_MESSAGES[request.part]))
    if (POLLED_PARTS.has(request.part)) {
        return loadPart(context, request, Promise.resolve(null), revisions).catch(failed)
    }
    const access = readProjectAccess(context, request)
    const project = access.then((result) => (result.state === 'open' ? result.project : null))
    const [{ state }, result] = await Promise.all([
        access,
        loadPart(context, request, project, revisions).catch(failed),
    ])
    return state === 'denied' ? homePartError(request.part, CANNOT_OPEN_PROJECT_MESSAGE) : result
}

function loadPart(
    context: Context,
    request: HomeSectionArgs,
    project: Promise<HomeProject | null>,
    revisions: HomeRevisions | undefined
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
        case 'revision':
            return loadRevision(context, request.project_id, revisions)
    }
}

async function loadRevision(
    context: Context,
    projectId: number,
    revisions: HomeRevisions | undefined
): Promise<HomeRevision> {
    return { part: 'revision', state: 'ready', rev: revisions ? await revisions.read(context, projectId) : null }
}

async function readProjectAccess(
    context: Context,
    { part, project_id }: Pick<HomeSectionArgs, 'part' | 'project_id'>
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
    const section = result.part === 'home' ? 'project' : `${result.part} section`
    switch (result.state) {
        case 'unavailable':
            return "PostHog home isn't available on this connection."
        case 'error':
            return `PostHog home couldn't load the ${section}: ${result.message}`
        default:
            return `PostHog home loaded the ${section}.`
    }
}
