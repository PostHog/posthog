import { RESOURCE_URI_META_KEY } from '@modelcontextprotocol/ext-apps/server'
import type { Tool as McpTool } from '@modelcontextprotocol/sdk/types.js'
import { z } from 'zod'

import { clientShellAccess, type ShellAccess } from '@/lib/client-detection'
import { isCustomerAgentCaller } from '@/lib/event-source'
import { buildJsSnippet } from '@/lib/js-snippet'
import { buildMCPAnalyticsGroups } from '@/lib/posthog/analytics'
import type { FlagValue } from '@/lib/posthog/flags'
import { MCP_SCOPE_PRESET, canWriteUserData, resolveScopePreset } from '@/lib/scope-preset'
import { formatPrompt } from '@/lib/utils'
import { withUiApp } from '@/resources/ui-apps'
import { GET_STARTED_RESOURCE_URI } from '@/resources/ui-apps.generated'
import BY_HAND from '@/templates/get-started/by-hand.md'
import CHAT_STEPS from '@/templates/get-started/chat.md'
import CODING_AGENT_STEPS from '@/templates/get-started/coding-agent.md'
import EITHER_STEPS from '@/templates/get-started/either.md'
import TOOL_DESCRIPTION from '@/templates/get-started/tool-description.md'
import { EXEC_TOOL_NAME, EXEC_WRITE_TOOL_NAME } from '@/tools/exec-names'
import {
    type CachedProject,
    type Context,
    type OrgDataFreshness,
    POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY,
    type ZodObjectAny,
} from '@/tools/types'
import { GET_STARTED_TOOL_NAME, type GetStartedCardData } from '@/ui-apps/apps/get-started-card'

import { getEffectiveMCPClientIdentity } from './mcp-context'
import type { ResolvedState } from './request-state-resolver'
import { toMcpInputSchema } from './tool-catalog'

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

const SETUP_PROMPT = 'Set up PostHog with https://posthog.com/install.sh'
const EU_SETUP_PROMPT = `${SETUP_PROMPT}. My PostHog account is on the EU cloud.`

const NO_EVENTS = 'PostHog project {project_id} has no events yet.'
const FIRST_EVENT = 'PostHog project {project_id} received its first event, so event queries can return rows.'
const DATA_CHECK_UNAVAILABLE =
    'PostHog could not check whether project {project_id} has received data. Call get-started again in a minute.'
const HOG_FALLBACK =
    'Add PostHog by hand only if every hog install method above fails. The project token is `{api_token}` and the API host is {api_host}. Project settings show the install code for each platform at {settings_url}. Any code can also send events to the capture API at `{api_host}/i/v0/e/`, with the project token as `api_key`.'
const REGION_NOTE =
    'The project is on {cloud}. When `hog setup` asks for `--reason` and `--products`, also pass `--region {region}`.'
const SETUP_AGENT =
    "PostHog's setup agent adds PostHog to a GitHub repository and opens a pull request for the user to review and merge. {github_step}"
const GITHUB_CONNECTED = 'This project is connected to GitHub, so {start_call} starts the setup agent on a repository.'
const GITHUB_NOT_CONNECTED =
    'The user connects GitHub to this project at {github_connect_url}. After that, {start_call} starts the setup agent on a repository.'
const SETUP_PROMPT_STEP =
    'A coding agent, such as Claude Code, can also set up PostHog. The user opens the coding agent in the folder of their app and pastes this prompt: `{setup_prompt}`. The coding agent then runs `hog setup`.'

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

// The experiment measures signups through the Claude connector and through coding agents that can run the setup
// prompt, so every other client stays out of every arm. A connection that narrows its tool list gets no extra tool, and
// a read-only connection or credential gets no setup steps, because the steps change files and project settings.
function isExperimentCaller(caller: GetStartedCaller): boolean {
    const { requestContext } = caller
    return (
        !caller.isImpersonated &&
        !caller.suppressAnalytics &&
        !caller.isTaskBound &&
        !caller.sandboxTaskId &&
        resolveScopePreset(caller.apiKeyScopes) === MCP_SCOPE_PRESET.USER &&
        canWriteUserData(caller.apiKeyScopes) &&
        (caller.clientProfile.isAnthropicConnector() || caller.clientProfile.shellAccess() === 'yes') &&
        !caller.clientProfile.isArtifactRuntime() &&
        !requestContext.readOnly &&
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
    // An organization that limits the MCP server to reads gets no setup steps. A read that fails leaves it out.
    if ((await context.stateManager.getMcpReadOnly()) !== false) {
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
    return servesGetStarted(state) && state.getStarted?.awaitingFirstEvent === true
}

// A client can keep a tool list from before the first event, so the treatment arms answer the call after the list drops the tool.
export function servesGetStarted(state: Pick<ResolvedState, 'getStarted'>): boolean {
    return state.getStarted?.variant === 'text' || state.getStarted?.variant === 'card'
}

// The card's labels name Claude, so a coding agent in the card arm gets the text arm's steps instead.
function showsCard(state: Pick<ResolvedState, 'getStarted' | 'clientProfile'>): boolean {
    return state.getStarted?.variant === 'card' && state.clientProfile.isAnthropicConnector()
}

export function buildGetStartedToolEntry(state: Pick<ResolvedState, 'getStarted' | 'clientProfile'>): McpTool {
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

type GetStartedCardResult = GetStartedCardData & { [POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY]: string }

interface GetStartedToolDefinition {
    name: string
    schema: ZodObjectAny
    handler: (context: Context) => Promise<string | GetStartedCardResult>
    _meta?: { ui: { resourceUri: string } }
}

export function createGetStartedTool(state: ResolvedState): GetStartedToolDefinition {
    if (!showsCard(state)) {
        return {
            name: GET_STARTED_TOOL_NAME,
            schema: GET_STARTED_SCHEMA,
            handler: async (context) => getStartedText(context, state, await readProject(context)),
        }
    }
    return withUiApp<GetStartedToolDefinition>('get-started', {
        name: GET_STARTED_TOOL_NAME,
        schema: GET_STARTED_SCHEMA,
        handler: (context) => getStartedCard(context, state),
    })
}

interface ProjectRead {
    project: CachedProject
    receivedData: boolean | undefined
}

// The steps carry the project token, so the read goes to the API, which checks that the user still has access.
async function readProject(context: Context): Promise<ProjectRead> {
    const project = await context.stateManager.fetchProject()
    return { project, receivedData: await projectHasData(context, project) }
}

// The text goes to the model, and to the user on a client that cannot show the card.
async function getStartedCard(context: Context, state: ResolvedState): Promise<GetStartedCardResult> {
    const read = await readProject(context)
    const { project } = read
    const projectId = String(project.id)
    const card: GetStartedCardData = {
        project_id: project.id,
        project_name: project.name ?? '',
        has_events: read.receivedData === true,
        issued_at: new Date().toISOString(),
        shell_access: callerShellAccess(state),
        hog_prompt: setupPrompt(project),
        github_connect_url: await cardGitHubConnectUrl(context, state, projectId),
        snippet: buildJsSnippet({ projectToken: project.api_token, apiHost: project.api_host }),
        conversation_id: cardConversationId(state.requestContext),
        _posthogUrl: settingsUrl(context, projectId),
        analytics_groups: state.analyticsContext ? buildMCPAnalyticsGroups(state.analyticsContext) : {},
    }
    return { ...card, [POSTHOG_FORMATTED_RESULTS_OVERRIDE_KEY]: await getStartedText(context, state, read) }
}

// Not `state.clientProfile`, which is session-first: a pooled Anthropic session can switch products between calls.
function callerShellAccess({ requestContext, sessionContext }: ResolvedState): ShellAccess {
    const { mcpClientName, mcpVendorClient } = getEffectiveMCPClientIdentity(requestContext, sessionContext)
    return clientShellAccess({
        clientName: mcpClientName,
        vendorClient: mcpVendorClient,
        userAgent: requestContext.clientUserAgent,
    })
}

// The card sends this back as `conversation_id` on each check. That argument selects the project only when the call
// carries no MCP session and no client conversation id.
function cardConversationId({
    mcpSessionId,
    clientConversation,
    mcpConversationId,
}: ResolvedState['requestContext']): string | null {
    return mcpSessionId || clientConversation ? null : (mcpConversationId ?? null)
}

async function getStartedText(
    context: Context,
    state: ResolvedState,
    { project, receivedData }: ProjectRead
): Promise<string> {
    const projectId = String(project.id)
    if (receivedData === undefined) {
        return formatPrompt(DATA_CHECK_UNAVAILABLE, { project_id: projectId })
    }
    if (receivedData) {
        return formatPrompt(FIRST_EVENT, { project_id: projectId })
    }
    const shellAccess = callerShellAccess(state)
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
    const fallback = formatPrompt(HOG_FALLBACK, {
        api_token: project.api_token,
        api_host: project.api_host,
        settings_url: settingsUrl(context, String(project.id)),
    })
    return `${hogSteps(project)}\n\n${fallback}`
}

function hogSteps(project: CachedProject): string {
    const cloud = projectCloud(project)
    return formatPrompt(CODING_AGENT_STEPS, {
        region_note: cloud ? `${formatPrompt(REGION_NOTE, { cloud: cloud.label, region: cloud.region })} ` : '',
        project_id: String(project.id),
    })
}

function setupPrompt(project: CachedProject): string {
    return projectCloud(project)?.region === 'eu' ? EU_SETUP_PROMPT : SETUP_PROMPT
}

function projectCloud(project: CachedProject): (typeof CLOUDS)[number] | undefined {
    return CLOUDS.find(({ apiHost }) => apiHost === project.api_host)
}

function byHand(context: Context, project: CachedProject): string {
    return formatPrompt(BY_HAND, {
        api_token: project.api_token,
        api_host: project.api_host,
        settings_url: settingsUrl(context, String(project.id)),
    })
}

// The card arm names the card's setup prompt, so the model knows every route the card shows. The prompt is in the
// text itself, so the step also works on a client that cannot show the card.
async function chatSteps(context: Context, state: ResolvedState, project: CachedProject): Promise<string> {
    return formatPrompt(CHAT_STEPS, {
        setup_agent: await setupAgentStep(context, state, String(project.id)),
        by_hand: byHand(context, project),
        setup_prompt: showsCard(state) ? formatPrompt(SETUP_PROMPT_STEP, { setup_prompt: setupPrompt(project) }) : '',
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
