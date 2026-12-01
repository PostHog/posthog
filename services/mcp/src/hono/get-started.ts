import type { Tool as McpTool } from '@modelcontextprotocol/sdk/types.js'
import { z } from 'zod'

import { isAnthropicCommandRunner } from '@/lib/client-detection'
import { POSTHOG_EU_BASE_URL, POSTHOG_US_BASE_URL } from '@/lib/constants'
import { isCustomerAgentCaller } from '@/lib/event-source'
import type { FlagValue } from '@/lib/posthog/flags'
import { MCP_SCOPE_PRESET, resolveScopePreset } from '@/lib/scope-preset'
import { formatPrompt } from '@/lib/utils'
import CHAT_STEPS from '@/templates/get-started/chat.md'
import CODING_AGENT_STEPS from '@/templates/get-started/coding-agent.md'
import TOOL_DESCRIPTION from '@/templates/get-started/tool-description.md'
import { EXEC_TOOL_NAME, EXEC_WRITE_TOOL_NAME } from '@/tools/exec-names'
import type { CachedProject, Context, ZodObjectAny } from '@/tools/types'

import { getEffectiveMCPClientIdentity } from './mcp-context'
import type { ResolvedState } from './request-state-resolver'

export const GET_STARTED_TOOL_NAME = 'get-started'
export const MCP_GET_STARTED_FLAG = 'mcp-get-started-tool'
export const GET_STARTED_TOOL_DESCRIPTION = TOOL_DESCRIPTION.trim()

const WIZARD_INSTALL_START_TOOL = 'wizard-install-start'

const CLOUD_HOSTS = [
    { region: 'us', label: 'US Cloud', app: POSTHOG_US_BASE_URL, api: 'https://us.i.posthog.com' },
    { region: 'eu', label: 'EU Cloud', app: POSTHOG_EU_BASE_URL, api: 'https://eu.i.posthog.com' },
] as const

type CloudHost = (typeof CLOUD_HOSTS)[number]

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

// The experiment measures signups through the claude.ai connector, so every other client stays out of every arm.
function isExperimentCaller(caller: GetStartedCaller): boolean {
    return (
        !caller.isImpersonated &&
        !caller.suppressAnalytics &&
        !caller.isTaskBound &&
        !caller.sandboxTaskId &&
        resolveScopePreset(caller.apiKeyScopes) === MCP_SCOPE_PRESET.USER &&
        caller.clientProfile.isAnthropicClient() &&
        !caller.clientProfile.isArtifactRuntime() &&
        isCustomerAgentCaller({
            mcpConsumer: caller.clientProfile.consumer,
            clientUserAgent: caller.requestContext.clientUserAgent,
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
        title: 'Set up PostHog',
        description: GET_STARTED_TOOL_DESCRIPTION,
        inputSchema: { type: 'object', properties: {} },
        annotations: { destructiveHint: false, idempotentHint: true, openWorldHint: false, readOnlyHint: true },
    }
}

export function createGetStartedTool(state: ResolvedState): {
    name: string
    schema: ZodObjectAny
    handler: (context: Context) => Promise<string>
} {
    return {
        name: GET_STARTED_TOOL_NAME,
        schema: z.object({}),
        handler: (context) => getStartedText(context, state),
    }
}

async function getStartedText(context: Context, state: ResolvedState): Promise<string> {
    const project = await context.stateManager.getCachedOrFetchProject()
    if (!project) {
        throw new Error('The active project could not be read.')
    }
    const subject = `PostHog project "${project.name}" (ID ${project.id})`
    if (project.ingested_event) {
        return `${subject} received its first event, so PostHog queries return data.`
    }
    const host = CLOUD_HOSTS.find(({ app }) => app === context.api.publicBaseUrl.replace(/\/+$/, ''))
    const { mcpVendorClient } = getEffectiveMCPClientIdentity(state.requestContext, state.sessionContext)
    const steps = isAnthropicCommandRunner(mcpVendorClient)
        ? codingAgentSteps(project, host)
        : await chatSteps(context, state, project, host)
    return `${subject} has no events yet.\n\n${steps}`
}

function codingAgentSteps(project: CachedProject, host: CloudHost | undefined): string {
    return formatPrompt(CODING_AGENT_STEPS, {
        region_note: host
            ? `The project is on ${host.label}. When \`hog setup\` asks for \`--reason\` and \`--products\`, also pass \`--region ${host.region}\`. `
            : '',
        project_id: String(project.id),
    })
}

async function chatSteps(
    context: Context,
    state: ResolvedState,
    project: CachedProject,
    host: CloudHost | undefined
): Promise<string> {
    const projectId = String(project.id)
    return formatPrompt(CHAT_STEPS, {
        setup_agent: await setupAgentStep(context, state, projectId),
        api_token: project.api_token,
        api_host: host?.api ?? context.api.publicBaseUrl,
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
    const github = integrationKinds?.includes('github')
        ? `This project is connected to GitHub, so ${startCall} starts the setup agent on a repository.`
        : `The user connects GitHub to this project at ${githubConnectUrl(context.api.publicBaseUrl, projectId)}. After that, ${startCall} starts the setup agent on a repository.`
    return `PostHog's setup agent adds PostHog to a GitHub repository and opens a pull request for the user to review and merge. ${github}`
}

function githubConnectUrl(publicBaseUrl: string, projectId: string): string {
    const query = new URLSearchParams({ project_id: projectId, connect_from: 'mcp' })
    return `${publicBaseUrl.replace(/\/+$/, '')}/integrations/connect/github/?${query.toString()}`
}
