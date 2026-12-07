import { RESOURCE_URI_META_KEY } from '@modelcontextprotocol/ext-apps/server'
import type { Tool as McpTool } from '@modelcontextprotocol/sdk/types.js'
import { z } from 'zod'

import type { Result } from '@/api/client'
import type { Schemas } from '@/api/generated'
import { vendorShellAccess } from '@/lib/client-detection'
import { MCPToolResultError, PostHogApiError, PostHogPermissionError } from '@/lib/errors'
import { buildJsSnippet } from '@/lib/js-snippet'
import { isChatGptAppConnection, isChatGptConnection } from '@/lib/oauth-constants'
import { buildMCPAnalyticsGroups } from '@/lib/posthog/analytics'
import type { FlagValue } from '@/lib/posthog/flags'
import { withUiApp } from '@/resources/ui-apps'
import { HOME_RESOURCE_URI } from '@/resources/ui-apps.generated'
import TOOL_DESCRIPTION from '@/templates/home/tool-description.md'
import { EXEC_READ_TOOL_NAME, EXEC_TOOL_NAME, EXEC_WRITE_TOOL_NAME } from '@/tools/exec-names'
import {
    type CachedProject,
    type Context,
    POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY,
    type ZodObjectAny,
} from '@/tools/types'
import {
    HOME_DATA_TOOL_NAME,
    HOME_TOOL_NAME,
    type HomeData,
    type HomeExecTools,
    type HomeProjectRef,
    type HomeResult,
    type HomeSetup,
} from '@/ui-apps/apps/home-data'

import {
    cardConversationId,
    type ExperimentCaller,
    isClaudeConnector,
    isExperimentAudience,
    organizationHasData,
    projectHasData,
    type ProjectRead,
    readProject,
    setupAgentGitHub,
    setupCloud,
} from './get-started'
import { captureHomeError, type HomeToolName, startDeadline } from './home-data-api'
import { loadHomeInsights } from './home-insights'
import { getEffectiveMCPClientIdentity } from './mcp-context'
import type { ResolvedState } from './request-state-resolver'
import { toMcpInputSchema } from './tool-catalog'

export const MCP_HOME_FLAG = 'mcp-home'
export const HOME_TOOL_DESCRIPTION = TOOL_DESCRIPTION.trim()
export const HOME_GLOBAL_ENTRYPOINT_META = { 'openai/ui': { entrypoints: [{ type: 'global' }] } } as const

const HOME_TOOL_TITLE = 'PostHog home'
const HOME_TOOL_ANNOTATIONS = {
    destructiveHint: false,
    idempotentHint: true,
    openWorldHint: true,
    readOnlyHint: true,
} as const
const HOME_SCHEMA = z.object({
    project_id: z
        .number()
        .int()
        .positive()
        .optional()
        .describe('ID of the PostHog project to show. Leave it out to show the active project.'),
})

const OTHER_PROJECT_TIMEOUT_MS = 3 * 1000

const UNAVAILABLE_TEXT =
    "PostHog home isn't available on this connection. Use the other PostHog tools to answer questions about PostHog data."

export type HomeVariant = 'control' | 'test'
export type HomeHost = 'claude' | 'claude_code' | 'chatgpt'

export interface HomeAccess {
    host: HomeHost
    flag: FlagValue
    audience: boolean
    awaitingFirstEvent: boolean
}

type HomeCaller = ExperimentCaller & Pick<ResolvedState, 'heldTools'>

function isHomeVariant(flag: FlagValue): flag is HomeVariant {
    return flag === 'control' || flag === 'test'
}

// Codex also signs in with the published ChatGPT app's OAuth client, so that client needs a host that renders apps.
// Other ChatGPT clients connect only to a development server. There the desktop app uses the same MCP client as Codex
// in a terminal, which declares no MCP Apps support, so the server cannot tell the two apart.
function homeHost({ oauthClientId, clientProfile }: ExperimentCaller): HomeHost | undefined {
    if (clientProfile.uiSupported === false) {
        return undefined
    }
    if (isChatGptConnection(oauthClientId)) {
        return clientProfile.isRenderUiHost() || !isChatGptAppConnection(oauthClientId) ? 'chatgpt' : undefined
    }
    if (!isClaudeConnector(clientProfile)) {
        return undefined
    }
    return clientProfile.isClaudeCode() ? 'claude_code' : 'claude'
}

// The page loads its sections through `home-data`, so a connection that narrows away either tool gets neither.
function isHomeAudience(caller: HomeCaller): boolean {
    return [HOME_TOOL_NAME, HOME_DATA_TOOL_NAME].every(
        (toolName) => isExperimentAudience(caller, toolName) && (caller.heldTools?.has(toolName) ?? true)
    )
}

export async function resolveHomeAccess(
    context: Context,
    flag: FlagValue,
    caller: HomeCaller
): Promise<HomeAccess | undefined> {
    const host = homeHost(caller)
    if (!host) {
        return undefined
    }
    const audience = isHomeAudience(caller)
    const awaitingFirstEvent =
        audience && host === 'claude' && isHomeVariant(flag) && !(await organizationHasData(context))
    return { host, flag, audience, awaitingFirstEvent }
}

// OpenAI caches the app's tool list across its accounts, so ChatGPT callers cannot be split into arms. There the flag
// only switches the tool off, and only Claude callers report an exposure.
export function listsHome({ home }: Pick<ResolvedState, 'home'>): boolean {
    if (!home?.audience) {
        return false
    }
    return home.host === 'chatgpt' ? isHomeVariant(home.flag) : home.host === 'claude' && home.flag === 'test'
}

// The experiment measures organizations that have not sent their first event, as get-started does.
export function reportsHomeExposure({ home }: Pick<ResolvedState, 'home'>): boolean {
    return home?.host === 'claude' && home.awaitingFirstEvent
}

// A host opens the page from a tool list it may have cached for another account or before the flag changed, so every
// Claude and ChatGPT call gets an answer, even one the list leaves out.
export function dispatchesHome({ home }: Pick<ResolvedState, 'home'>): boolean {
    return home !== undefined
}

// The connector names Claude Code only on calls, so a Claude Code session can list the page, and the test arm serves it
// there too.
export function servesHomePage({ home }: Pick<ResolvedState, 'home'>): boolean {
    if (!home?.audience) {
        return false
    }
    return home.host === 'chatgpt' ? isHomeVariant(home.flag) : home.flag === 'test'
}

export function buildHomeToolEntry(): McpTool {
    return {
        name: HOME_TOOL_NAME,
        title: HOME_TOOL_TITLE,
        description: HOME_TOOL_DESCRIPTION,
        inputSchema: toMcpInputSchema(HOME_SCHEMA),
        annotations: { ...HOME_TOOL_ANNOTATIONS },
        _meta: {
            ui: { resourceUri: HOME_RESOURCE_URI },
            [RESOURCE_URI_META_KEY]: HOME_RESOURCE_URI,
            ...HOME_GLOBAL_ENTRYPOINT_META,
        },
    }
}

// A host opens an entry point with `{}`, and Claude asks that every input of the opened tool be optional. Analytics
// marks the `context` argument it adds as required, so this runs after analytics has added it.
export function withOptionalHomeInputs(tools: McpTool[]): McpTool[] {
    return tools.map((tool) => {
        if (tool.name !== HOME_TOOL_NAME || tool.inputSchema.required === undefined) {
            return tool
        }
        const { required: _required, ...inputSchema } = tool.inputSchema
        return { ...tool, inputSchema }
    })
}

type HomeToolResult = HomeResult & { [POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY]: string }

interface HomeToolDefinition {
    name: string
    schema: ZodObjectAny
    handler: (context: Context, args: unknown) => Promise<HomeToolResult>
    _meta?: { ui: { resourceUri: string } }
}

export class CannotOpenProjectError extends MCPToolResultError {
    constructor(projectId: number) {
        super(
            `PostHog can't open project ${projectId}. It doesn't exist, or the user has no access to it. Leave out project_id to open the active project.`,
            'permission'
        )
    }
}

export function createHomeTool(state: ResolvedState): HomeToolDefinition {
    return withUiApp<HomeToolDefinition>('home', {
        name: HOME_TOOL_NAME,
        schema: HOME_SCHEMA,
        handler: async (context, args) => {
            if (!servesHomePage(state)) {
                return { state: 'unavailable', [POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY]: UNAVAILABLE_TEXT }
            }
            const home = await loadHome(context, state, HOME_SCHEMA.parse(args).project_id ?? null, HOME_TOOL_NAME)
            return { ...home, [POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY]: homeText(home) }
        },
    })
}

export async function loadHome(
    context: Context,
    state: ResolvedState,
    projectId: number | null,
    tool: HomeToolName
): Promise<HomeData> {
    const { project, receivedData } =
        projectId === null ? await readProject(context) : await readProjectById(context, projectId)
    const hasEvents = receivedData ?? null
    const [setup, otherProject, gallery] = await Promise.all([
        hasEvents === false ? loadSetup(context, state, project) : null,
        hasEvents === false ? loadOtherProject(context, project, tool) : null,
        hasEvents === false ? { insights: [], failed: false } : loadHomeInsights(context, String(project.id), tool),
    ])
    return {
        state: 'ready',
        project_id: project.id,
        project_name: project.name ?? '',
        has_events: hasEvents,
        issued_at: new Date().toISOString(),
        conversation_id: cardConversationId(state.requestContext),
        _posthogUrl: context.api.getProjectBaseUrl(String(project.id)),
        analytics_groups: buildMCPAnalyticsGroups({ organizationId: project.organization, projectUuid: project.uuid }),
        other_project: otherProject,
        setup,
        insights: gallery.insights,
        insights_failed: gallery.failed,
    }
}

// The API read checks that the user can access the project, and it leaves the session's active project unchanged.
async function readProjectById(context: Context, projectId: number): Promise<ProjectRead> {
    const result: Result<CachedProject> = await context.api.projects().get({ projectId: String(projectId) })
    if (!result.success) {
        throw cannotOpen(result.error) ? new CannotOpenProjectError(projectId) : result.error
    }
    return { project: result.data, receivedData: await projectHasData(context, result.data) }
}

// A missing scope keeps its own error, because it names the scope the user can grant.
function cannotOpen(error: unknown): boolean {
    return (
        (error instanceof PostHogPermissionError && error.missingScope === undefined) ||
        (error instanceof PostHogApiError && (error.status === 403 || error.status === 404))
    )
}

async function loadSetup(context: Context, state: ResolvedState, project: CachedProject): Promise<HomeSetup> {
    const projectId = String(project.id)
    const { mcpVendorClient } = getEffectiveMCPClientIdentity(state.requestContext, state.sessionContext)
    const github = await setupAgentGitHub(context, state, projectId)
    return {
        shell_access: vendorShellAccess(mcpVendorClient, state.requestContext.clientUserAgent),
        exec_tools: execTools(state),
        cloud: setupCloud(project),
        snippet: buildJsSnippet({ projectToken: project.api_token, apiHost: project.api_host }),
        github:
            typeof github === 'object' ? { state: 'not_connected', connect_url: github.connectUrl } : { state: github },
        data_source_url: `${context.api.getProjectBaseUrl(projectId)}/data-warehouse/new-source`,
    }
}

function execTools({ splitWrites }: Pick<ResolvedState, 'splitWrites'>): HomeExecTools {
    return splitWrites
        ? { read: EXEC_READ_TOOL_NAME, write: EXEC_WRITE_TOOL_NAME }
        : { read: EXEC_TOOL_NAME, write: EXEC_TOOL_NAME }
}

// The organization read names the projects, and the data freshness lookup that decided this project has no events
// is cached, so it ranks them without another request.
async function loadOtherProject(
    context: Context,
    project: CachedProject,
    tool: HomeToolName
): Promise<HomeProjectRef | null> {
    const deadline = startDeadline(OTHER_PROJECT_TIMEOUT_MS)
    try {
        const [organization, freshness] = await Promise.all([
            context.api.request<Schemas.Organization>({
                method: 'GET',
                path: `/api/organizations/${encodeURIComponent(project.organization)}/`,
                timeoutMs: OTHER_PROJECT_TIMEOUT_MS,
                signal: deadline.signal,
            }),
            context.stateManager.getOrFetchOrgDataFreshness().catch(() => undefined),
        ])
        const freshnessByTeam = new Map(freshness?.map(({ team_id, freshness }) => [team_id, freshness]))
        const candidates = organization.teams.flatMap((team) => {
            const rank = activityRank(team, freshnessByTeam.get(team.id))
            return team.project_id === project.id || team.is_demo || rank === undefined ? [] : [{ team, rank }]
        })
        const [mostActive] = candidates.sort((a, b) => a.rank - b.rank)
        return mostActive ? { id: mostActive.team.project_id, name: mostActive.team.name } : null
    } catch (error) {
        captureHomeError(context, 'home', error, tool)
        return null
    } finally {
        deadline.clear()
    }
}

// `ingested_event` covers a project that the data freshness lookup leaves out.
function activityRank(team: Schemas.OrganizationTeamBasic, freshness: string | undefined): number | undefined {
    if (freshness === 'live') {
        return 0
    }
    if (freshness === 'stale') {
        return 1
    }
    return team.ingested_event ? 2 : undefined
}

// Project and chart names come from users, so they stay quoted as data.
function homeText(home: HomeData): string {
    const sentences = [`PostHog home shows project ${JSON.stringify(home.project_name)} (ID ${home.project_id}).`]
    if (home.has_events === false) {
        sentences.push('The project has no events yet, so the page shows the steps to send the first event.')
        if (home.other_project) {
            sentences.push(
                `Project ${JSON.stringify(home.other_project.name)} (ID ${home.other_project.id}) in the same organization has events.`
            )
        }
        return sentences.join(' ')
    }
    sentences.push(
        home.has_events ? 'The project has events.' : "PostHog couldn't check whether the project has events."
    )
    if (home.insights_failed) {
        sentences.push("PostHog couldn't load the project's charts.")
    } else if (home.insights.length === 0) {
        sentences.push('The project has no saved charts yet.')
    } else {
        sentences.push(
            `The page shows these charts: ${home.insights.map(({ name }) => JSON.stringify(name)).join(', ')}.`
        )
    }
    return sentences.join(' ')
}
