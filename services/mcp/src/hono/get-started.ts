import type { Tool as McpTool } from '@modelcontextprotocol/sdk/types.js'
import { z } from 'zod'

import { vendorShellAccess } from '@/lib/client-detection'
import { isCustomerAgentCaller } from '@/lib/event-source'
import type { FlagValue } from '@/lib/posthog/flags'
import { MCP_SCOPE_PRESET, resolveScopePreset } from '@/lib/scope-preset'
import { formatPrompt } from '@/lib/utils'
import CHAT_STEPS from '@/templates/get-started/chat.md'
import CODING_AGENT_STEPS from '@/templates/get-started/coding-agent.md'
import EITHER_STEPS from '@/templates/get-started/either.md'
import TOOL_DESCRIPTION from '@/templates/get-started/tool-description.md'
import { EXEC_TOOL_NAME, EXEC_WRITE_TOOL_NAME } from '@/tools/exec-names'
import type { CachedProject, Context, ZodObjectAny } from '@/tools/types'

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

const NO_EVENTS = '{project} has no events yet.'
const FIRST_EVENT = '{project} received its first event, so event queries can return rows.'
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
    // A project that could not be read counts as one with events, so a failed read neither lists the tool nor reports an exposure.
    const project = await context.stateManager.getCachedOrFetchProject().catch(() => undefined)
    return { variant: flag, awaitingFirstEvent: project?.ingested_event === false }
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
    const project = await context.stateManager.getCachedOrFetchProject()
    if (!project) {
        throw new Error('The active project could not be read.')
    }
    // JSON quoting keeps a name with line breaks on one line, so a renamed project cannot add a step of its own.
    const label = `PostHog project ${JSON.stringify(project.name)} (ID ${project.id})`
    if (project.ingested_event) {
        return formatPrompt(FIRST_EVENT, { project: label })
    }
    const { mcpVendorClient } = getEffectiveMCPClientIdentity(state.requestContext, state.sessionContext)
    const shellAccess = vendorShellAccess(mcpVendorClient)
    const steps =
        shellAccess === 'yes'
            ? hogSteps(project)
            : shellAccess === 'maybe'
              ? formatPrompt(EITHER_STEPS, {
                    hog_steps: hogSteps(project),
                    chat_steps: await chatSteps(context, state, project),
                })
              : await chatSteps(context, state, project)
    return `${formatPrompt(NO_EVENTS, { project: label })}\n\n${steps}`
}

function hogSteps(project: CachedProject): string {
    const cloud = CLOUDS.find(({ apiHost }) => apiHost === project.api_host)
    return formatPrompt(CODING_AGENT_STEPS, {
        region_note: cloud ? `${formatPrompt(REGION_NOTE, { cloud: cloud.label, region: cloud.region })} ` : '',
        project_id: String(project.id),
    })
}

async function chatSteps(context: Context, state: ResolvedState, project: CachedProject): Promise<string> {
    const projectId = String(project.id)
    return formatPrompt(CHAT_STEPS, {
        setup_agent: await setupAgentStep(context, state, projectId),
        api_token: project.api_token,
        api_host: project.api_host,
        settings_url: `${context.api.getProjectBaseUrl(projectId)}/settings/environment-details#snippet`,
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
