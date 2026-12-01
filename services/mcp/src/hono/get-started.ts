import { RESOURCE_URI_META_KEY } from '@modelcontextprotocol/ext-apps/server'
import type { Tool as McpTool } from '@modelcontextprotocol/sdk/types.js'
import { z } from 'zod'

import { vendorShellAccess } from '@/lib/client-detection'
import { isCustomerAgentCaller } from '@/lib/event-source'
import { buildJsSnippet } from '@/lib/js-snippet'
import { buildMCPAnalyticsGroups } from '@/lib/posthog/analytics'
import type { FlagValue } from '@/lib/posthog/flags'
import { MCP_SCOPE_PRESET, resolveScopePreset } from '@/lib/scope-preset'
import { formatPrompt } from '@/lib/utils'
import { GET_STARTED_RESOURCE_URI } from '@/resources/ui-apps.generated'
import CHAT_STEPS from '@/templates/get-started/chat.md'
import CODING_AGENT_STEPS from '@/templates/get-started/coding-agent.md'
import EITHER_STEPS from '@/templates/get-started/either.md'
import TOOL_DESCRIPTION from '@/templates/get-started/tool-description.md'
import { EXEC_TOOL_NAME, EXEC_WRITE_TOOL_NAME } from '@/tools/exec-names'
import {
    type CachedProject,
    type Context,
    POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY,
    type ZodObjectAny,
} from '@/tools/types'
import type { GetStartedCardData } from '@/ui-apps/apps/get-started-card'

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

export type GetStartedVariant = 'control' | 'text' | 'card'

export interface GetStartedExperiment {
    variant: GetStartedVariant
    awaitingFirstEvent: boolean
}

function isGetStartedVariant(flag: FlagValue): flag is GetStartedVariant {
    return flag === 'control' || flag === 'text' || flag === 'card'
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
    if (!isGetStartedVariant(flag) || !isExperimentCaller(caller)) {
        return undefined
    }
    // A project that could not be read counts as one with events, so a failed read neither lists the tool nor reports an exposure.
    const project = await context.stateManager.getCachedOrFetchProject().catch(() => undefined)
    return { variant: flag, awaitingFirstEvent: project?.ingested_event === false }
}

export function listsGetStarted(state: Pick<ResolvedState, 'getStarted'>): boolean {
    return servesGetStarted(state) && state.getStarted?.awaitingFirstEvent === true
}

// A client can keep a tool list from before the first event, so the treatment arms answer the call after the list drops the tool.
export function servesGetStarted(state: Pick<ResolvedState, 'getStarted'>): boolean {
    return state.getStarted?.variant === 'text' || state.getStarted?.variant === 'card'
}

function showsCard(state: Pick<ResolvedState, 'getStarted'>): boolean {
    return state.getStarted?.variant === 'card'
}

export function buildGetStartedToolEntry(state: Pick<ResolvedState, 'getStarted'>): McpTool {
    return {
        name: GET_STARTED_TOOL_NAME,
        title: GET_STARTED_TOOL_TITLE,
        description: GET_STARTED_TOOL_DESCRIPTION,
        inputSchema: toMcpInputSchema(GET_STARTED_SCHEMA),
        annotations: { ...GET_STARTED_TOOL_ANNOTATIONS },
        ...(showsCard(state)
            ? {
                  _meta: {
                      ui: { resourceUri: GET_STARTED_RESOURCE_URI },
                      [RESOURCE_URI_META_KEY]: GET_STARTED_RESOURCE_URI,
                  },
              }
            : {}),
    }
}

export function createGetStartedTool(state: ResolvedState): {
    name: string
    schema: ZodObjectAny
    handler: (context: Context) => Promise<unknown>
    _meta?: { ui: { resourceUri: string } }
} {
    if (!showsCard(state)) {
        return {
            name: GET_STARTED_TOOL_NAME,
            schema: GET_STARTED_SCHEMA,
            handler: async (context) => getStartedText(context, state, await readProject(context)),
        }
    }
    return {
        name: GET_STARTED_TOOL_NAME,
        schema: GET_STARTED_SCHEMA,
        handler: (context) => getStartedCard(context, state),
        _meta: { ui: { resourceUri: GET_STARTED_RESOURCE_URI } },
    }
}

async function readProject(context: Context): Promise<CachedProject> {
    const project = await context.stateManager.getCachedOrFetchProject()
    if (!project) {
        throw new Error('The active project could not be read.')
    }
    return project
}

// The text goes to the model, and to the user on a client that cannot show the card.
async function getStartedCard(context: Context, state: ResolvedState): Promise<Record<string, unknown>> {
    const project = await readProject(context)
    const projectId = String(project.id)
    const { mcpVendorClient } = getEffectiveMCPClientIdentity(state.requestContext, state.sessionContext)
    const card: GetStartedCardData = {
        project_id: project.id,
        project_name: project.name ?? '',
        has_events: project.ingested_event,
        shell_access: vendorShellAccess(mcpVendorClient),
        hog_prompt: `Set up PostHog in this app.\n\n${hogSteps(project)}`,
        github_connect_url: await cardGitHubConnectUrl(context, state, projectId),
        snippet: buildJsSnippet({ projectToken: project.api_token, apiHost: project.api_host }),
        _posthogUrl: settingsUrl(context, projectId),
        analytics_groups: state.analyticsContext ? buildMCPAnalyticsGroups(state.analyticsContext) : {},
    }
    return { ...card, [POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY]: await getStartedText(context, state, project) }
}

async function getStartedText(context: Context, state: ResolvedState, project: CachedProject): Promise<string> {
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
        settings_url: settingsUrl(context, projectId),
    }).replace(/\n{3,}/g, '\n\n')
}

// The card shows a GitHub button only while the setup agent can run and GitHub still needs connecting.
async function cardGitHubConnectUrl(context: Context, state: ResolvedState, projectId: string): Promise<string | null> {
    const github = await setupAgentGitHub(context, state, projectId)
    return typeof github === 'object' ? github.connectUrl : null
}

function settingsUrl(context: Context, projectId: string): string {
    return `${context.api.getProjectBaseUrl(projectId)}/settings/environment-details#snippet`
}

async function setupAgentStep(context: Context, state: ResolvedState, projectId: string): Promise<string> {
    const github = await setupAgentGitHub(context, state, projectId)
    if (github === 'unavailable') {
        return ''
    }
    const startCall = state.useSingleExec
        ? `\`call ${WIZARD_INSTALL_START_TOOL} <json_input>\` in \`${state.splitWrites ? EXEC_WRITE_TOOL_NAME : EXEC_TOOL_NAME}\``
        : `the \`${WIZARD_INSTALL_START_TOOL}\` tool`
    const githubStep =
        github === 'connected'
            ? formatPrompt(GITHUB_CONNECTED, { start_call: startCall })
            : formatPrompt(GITHUB_NOT_CONNECTED, { github_connect_url: github.connectUrl, start_call: startCall })
    return formatPrompt(SETUP_AGENT, { github_step: githubStep })
}

async function setupAgentGitHub(
    context: Context,
    state: ResolvedState,
    projectId: string
): Promise<'unavailable' | 'connected' | { connectUrl: string }> {
    if (!state.allTools.some(({ name }) => name === WIZARD_INSTALL_START_TOOL)) {
        return 'unavailable'
    }
    const integrationKinds = await context.stateManager.getOrFetchIntegrationKinds(projectId).catch(() => undefined)
    return integrationKinds?.includes('github')
        ? 'connected'
        : { connectUrl: githubConnectUrl(context.api.publicBaseUrl, projectId) }
}

function githubConnectUrl(publicBaseUrl: string, projectId: string): string {
    const query = new URLSearchParams({ project_id: projectId, connect_from: 'mcp' })
    return `${publicBaseUrl.replace(/\/+$/, '')}/integrations/connect/github/?${query.toString()}`
}
