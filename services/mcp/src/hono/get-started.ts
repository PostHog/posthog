import type { Tool as McpTool } from '@modelcontextprotocol/sdk/types.js'
import { z } from 'zod'

import { vendorShellAccess } from '@/lib/client-detection'
import { isCustomerAgentCaller } from '@/lib/event-source'
import type { FlagValue } from '@/lib/posthog/flags'
import { MCP_SCOPE_PRESET, resolveScopePreset } from '@/lib/scope-preset'
import { formatPrompt } from '@/lib/utils'
import BY_HAND from '@/templates/get-started/by-hand.md'
import CHAT_STEPS from '@/templates/get-started/chat.md'
import CODING_AGENT_STEPS from '@/templates/get-started/coding-agent.md'
import EITHER_STEPS from '@/templates/get-started/either.md'
import TOOL_DESCRIPTION from '@/templates/get-started/tool-description.md'
import { EXEC_TOOL_NAME, EXEC_WRITE_TOOL_NAME } from '@/tools/exec-names'
import type { CachedProject, Context, OrgDataFreshness, ZodObjectAny } from '@/tools/types'

import { getEffectiveMCPClientIdentity } from './mcp-context'
import type { ResolvedState } from './request-state-resolver'
import { toMcpInputSchema } from './tool-catalog'

export const GET_STARTED_TOOL_NAME = 'get-started'
export const MCP_GET_STARTED_FLAG = 'mcp-get-started-tool'
export const GET_STARTED_TOOL_DESCRIPTION = TOOL_DESCRIPTION.trim()

const GET_STARTED_TOOL_TITLE = 'Set up PostHog'
const GET_STARTED_TOOL_ANNOTATIONS = {
    destructiveHint: false,
    idempotentHint: true,
    openWorldHint: true,
    readOnlyHint: true,
} as const
const GET_STARTED_SCHEMA = z.object({})

const WIZARD_INSTALL_START_TOOL = 'wizard-install-start'

const CLOUDS = [
    { region: 'us', label: 'US Cloud', apiHost: 'https://us.i.posthog.com' },
    { region: 'eu', label: 'EU Cloud', apiHost: 'https://eu.i.posthog.com' },
] as const

const NO_EVENTS = 'PostHog project {project_id} has no events yet.'
const FIRST_EVENT = 'PostHog project {project_id} received its first event, so event queries can return rows.'
const DATA_CHECK_UNAVAILABLE =
    'PostHog could not check whether project {project_id} has received data. Call get-started again in a minute.'
const HOG_FALLBACK =
    'If hog cannot be installed, for example because the environment blocks package installs, add PostHog by hand. {by_hand}'
const REGION_NOTE =
    'The project is on {cloud}. When `hog setup` asks for `--reason` and `--products`, also pass `--region {region}`.'
const SETUP_AGENT =
    "PostHog's setup agent adds PostHog to a GitHub repository and opens a pull request for the user to review and merge. {github_step}"
const GITHUB_CONNECTED = 'This project is connected to GitHub, so {start_call} starts the setup agent on a repository.'
const GITHUB_NOT_CONNECTED =
    'The user connects GitHub to this project at {github_connect_url}. After that, {start_call} starts the setup agent on a repository.'

export interface GetStartedExperiment {
    variant: 'control' | 'text'
    awaitingFirstEvent: boolean
}

type GetStartedCaller = Pick<
    ResolvedState,
    | 'isImpersonated'
    | 'suppressAnalytics'
    | 'isTaskBound'
    | 'sandboxTaskId'
    | 'apiKeyScopes'
    | 'oauthClientId'
    | 'clientProfile'
    | 'requestContext'
>

// The experiment measures signups through the Claude connector, so every other client stays out of every arm.
// A connection that narrows its tool list gets no extra tool.
function isExperimentCaller(caller: GetStartedCaller): boolean {
    const { requestContext } = caller
    return (
        !caller.isImpersonated &&
        !caller.suppressAnalytics &&
        !caller.isTaskBound &&
        !caller.sandboxTaskId &&
        resolveScopePreset(caller.apiKeyScopes) === MCP_SCOPE_PRESET.USER &&
        caller.clientProfile.isAnthropicConnector() &&
        !caller.clientProfile.isArtifactRuntime() &&
        !requestContext.tools?.length &&
        !requestContext.features?.length &&
        !requestContext.excludeTools?.includes(GET_STARTED_TOOL_NAME) &&
        isCustomerAgentCaller({
            mcpConsumer: caller.clientProfile.consumer,
            clientUserAgent: requestContext.clientUserAgent,
            apiKeyScopes: caller.apiKeyScopes,
            oauthClientId: caller.oauthClientId,
        })
    )
}

export async function resolveGetStartedExperiment(
    context: Context,
    flag: FlagValue,
    caller: GetStartedCaller
): Promise<GetStartedExperiment | undefined> {
    if ((flag !== 'control' && flag !== 'text') || !isExperimentCaller(caller)) {
        return undefined
    }
    return { variant: flag, awaitingFirstEvent: !(await organizationHasData(context)) }
}

// The experiment is for organizations new to PostHog, so data of any kind in any of their projects counts.
// LLM analytics and error tracking data never set `ingested_event`, and the data freshness lookup sees them.
// A read that fails counts as data, so it neither lists the tool nor reports an exposure.
async function organizationHasData(context: Context): Promise<boolean> {
    const project = await context.stateManager.getCachedOrFetchProject().catch(() => undefined)
    if (project?.ingested_event !== false) {
        return true
    }
    const projects = await context.stateManager.getOrFetchOrgDataFreshness().catch(() => undefined)
    return !projects?.length || projects.some(hasData)
}

async function projectHasData(context: Context, project: CachedProject): Promise<boolean | undefined> {
    if (project.ingested_event) {
        return true
    }
    const projects = await context.stateManager.getOrFetchOrgDataFreshness().catch(() => undefined)
    const entry = projects?.find(({ team_id }) => team_id === project.id)
    return entry ? hasData(entry) : undefined
}

function hasData({ freshness }: OrgDataFreshness[number]): boolean {
    return freshness !== 'never'
}

export function listsGetStarted(state: Pick<ResolvedState, 'getStarted'>): boolean {
    return state.getStarted?.variant === 'text' && state.getStarted.awaitingFirstEvent
}

// A client can keep a tool list from before the first event, so the text arm answers the call after the list drops the tool.
export function servesGetStarted(state: Pick<ResolvedState, 'getStarted'>): boolean {
    return state.getStarted?.variant === 'text'
}

export function buildGetStartedToolEntry(): McpTool {
    return {
        name: GET_STARTED_TOOL_NAME,
        title: GET_STARTED_TOOL_TITLE,
        description: GET_STARTED_TOOL_DESCRIPTION,
        inputSchema: toMcpInputSchema(GET_STARTED_SCHEMA),
        annotations: { ...GET_STARTED_TOOL_ANNOTATIONS },
    }
}

export function createGetStartedTool(state: ResolvedState): {
    name: string
    schema: ZodObjectAny
    handler: (context: Context) => Promise<string>
} {
    return {
        name: GET_STARTED_TOOL_NAME,
        schema: GET_STARTED_SCHEMA,
        handler: (context) => getStartedText(context, state),
    }
}

async function getStartedText(context: Context, state: ResolvedState): Promise<string> {
    // The steps carry the project token, so the read goes to the API, which checks that the user still has access.
    const project = await context.stateManager.fetchProject()
    const projectId = String(project.id)
    const receivedData = await projectHasData(context, project)
    if (receivedData === undefined) {
        return formatPrompt(DATA_CHECK_UNAVAILABLE, { project_id: projectId })
    }
    if (receivedData) {
        return formatPrompt(FIRST_EVENT, { project_id: projectId })
    }
    const { mcpVendorClient } = getEffectiveMCPClientIdentity(state.requestContext, state.sessionContext)
    const shellAccess = vendorShellAccess(mcpVendorClient)
    const steps =
        shellAccess === 'yes'
            ? codingAgentSteps(context, project)
            : shellAccess === 'maybe'
              ? formatPrompt(EITHER_STEPS, {
                    hog_steps: hogSteps(project),
                    chat_steps: await chatSteps(context, state, project),
                })
              : await chatSteps(context, state, project)
    return `${formatPrompt(NO_EVENTS, { project_id: projectId })}\n\n${steps}`
}

function codingAgentSteps(context: Context, project: CachedProject): string {
    return `${hogSteps(project)}\n\n${formatPrompt(HOG_FALLBACK, { by_hand: byHand(context, project) })}`
}

function hogSteps(project: CachedProject): string {
    const cloud = CLOUDS.find(({ apiHost }) => apiHost === project.api_host)
    return formatPrompt(CODING_AGENT_STEPS, {
        region_note: cloud ? `${formatPrompt(REGION_NOTE, { cloud: cloud.label, region: cloud.region })} ` : '',
        project_id: String(project.id),
    })
}

function byHand(context: Context, project: CachedProject): string {
    return formatPrompt(BY_HAND, {
        api_token: project.api_token,
        api_host: project.api_host,
        settings_url: `${context.api.getProjectBaseUrl(String(project.id))}/settings/environment-details#snippet`,
    })
}

async function chatSteps(context: Context, state: ResolvedState, project: CachedProject): Promise<string> {
    return formatPrompt(CHAT_STEPS, {
        setup_agent: await setupAgentStep(context, state, String(project.id)),
        by_hand: byHand(context, project),
    }).replace(/\n{3,}/g, '\n\n')
}

async function setupAgentStep(context: Context, state: ResolvedState, projectId: string): Promise<string> {
    if (!state.allTools.some(({ name }) => name === WIZARD_INSTALL_START_TOOL)) {
        return ''
    }
    const startCall = state.useSingleExec
        ? `\`call ${WIZARD_INSTALL_START_TOOL} <json_input>\` in \`${state.splitWrites ? EXEC_WRITE_TOOL_NAME : EXEC_TOOL_NAME}\``
        : `the \`${WIZARD_INSTALL_START_TOOL}\` tool`
    const integrationKinds = await context.stateManager.getOrFetchIntegrationKinds(projectId).catch(() => undefined)
    const githubStep = integrationKinds?.includes('github')
        ? formatPrompt(GITHUB_CONNECTED, { start_call: startCall })
        : formatPrompt(GITHUB_NOT_CONNECTED, {
              github_connect_url: githubConnectUrl(context.api.publicBaseUrl, projectId),
              start_call: startCall,
          })
    return formatPrompt(SETUP_AGENT, { github_step: githubStep })
}

function githubConnectUrl(publicBaseUrl: string, projectId: string): string {
    const query = new URLSearchParams({ project_id: projectId, connect_from: 'mcp' })
    return `${publicBaseUrl.replace(/\/+$/, '')}/integrations/connect/github/?${query.toString()}`
}
