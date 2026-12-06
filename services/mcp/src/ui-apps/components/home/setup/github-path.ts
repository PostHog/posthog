import type { App } from '@modelcontextprotocol/ext-apps'

import { homeCall, type HomeProjectRef, type HomeResult } from '../../../apps/home-data'
import { parseToolResultContent } from '../../../hooks/useToolResult'
import { hostCannotCallTools, type PostHogToolCaller, toolErrorDetail, toolJson } from './posthog-tools'

export const REPOSITORY_PAGE_SIZE = 500
export const SETUP_AGENT_FIRST_POLL_MS = 5_000
export const SETUP_AGENT_POLL_INTERVAL_MS = 15_000
export const SETUP_AGENT_POLL_LIMIT_MS = 60 * 60_000
const MAX_FAILED_POLLS = 3
const CHAT_PROJECT_TIMEOUT_MS = 15_000

export interface SetupRepository {
    fullName: string
    pushedAt: string | null
    canPush: boolean
}

export interface RepositoryPage {
    repositories: SetupRepository[]
    hasMore: boolean
}

export type SetupAgentStage =
    | 'dispatching'
    | 'provisioning'
    | 'preparing_workspace'
    | 'selecting_app'
    | 'executing_wizard'
    | 'creating_artifacts'

export interface SetupAgentTask {
    name: string
    status: string
}

export interface SetupAgentStatus {
    status: string
    stage: SetupAgentStage | null
    errorCode: string | null
    pullRequestUrl: string | null
    tasks: SetupAgentTask[]
}

export type SetupAgentOutcome = 'running' | 'pull_request' | 'no_changes' | 'failed' | 'cancelled'

export type SetupAgentPollStep =
    | { state: 'polling'; failures: number; status: SetupAgentStatus | null }
    | { state: 'finished'; status: SetupAgentStatus }
    | { state: 'stopped'; reason: 'errors' | 'unsupported' }

export type SetupAgentPollAnswer = { json: unknown } | { error: unknown }

export type RepositoryLoad =
    | { state: 'ready'; integrationIds: number[]; page: RepositoryPage }
    | { state: 'failed'; reason: 'no_connection' | 'no_repositories' | 'error' | 'unsupported' }

export type GitHubConnection = 'connected' | 'not_connected' | 'failed'

export type ChatProjectCheck = { state: 'same' } | { state: 'other'; project: HomeProjectRef } | { state: 'unknown' }

export interface StartedRun {
    runId: string
    url: string | null
    repository: string
}

export type SetupAgentStart =
    | { state: 'started'; runId: string; url: string | null }
    | { state: 'failed'; detail: string | null }
    | { state: 'other_project'; chatProject: HomeProjectRef }
    | { state: 'project_unconfirmed' }
    | { state: 'unsupported' }

const STAGES: ReadonlySet<string> = new Set<SetupAgentStage>([
    'dispatching',
    'provisioning',
    'preparing_workspace',
    'selecting_app',
    'executing_wizard',
    'creating_artifacts',
])

function isRecord(value: unknown): value is Record<string, unknown> {
    return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function stringOrNull(value: unknown): string | null {
    return typeof value === 'string' && value ? value : null
}

export function parseGitHubIntegrationIds(json: unknown): number[] {
    const results = isRecord(json) && Array.isArray(json.results) ? json.results : []
    return results.flatMap((item) =>
        isRecord(item) && item.kind === 'github' && typeof item.id === 'number' ? [item.id] : []
    )
}

// An archived repository takes no pull request, so it is never offered.
export function parseRepositoryPage(json: unknown): RepositoryPage | null {
    if (!isRecord(json) || !Array.isArray(json.repositories)) {
        return null
    }
    const repositories = json.repositories.flatMap((item): SetupRepository[] => {
        if (!isRecord(item) || typeof item.full_name !== 'string' || !item.full_name || item.archived === true) {
            return []
        }
        return [{ fullName: item.full_name, pushedAt: stringOrNull(item.pushed_at), canPush: item.can_push !== false }]
    })
    return { repositories, hasMore: json.has_more === true }
}

// Most recently pushed first, because the repository a person is setting up is usually the one they work in.
export function mergeRepositoryPages(pages: RepositoryPage[]): RepositoryPage {
    const byName = new Map<string, SetupRepository>()
    for (const repository of pages.flatMap((page) => page.repositories)) {
        if (!byName.has(repository.fullName)) {
            byName.set(repository.fullName, repository)
        }
    }
    const repositories = [...byName.values()].sort(
        (a, b) =>
            (b.pushedAt ?? '').localeCompare(a.pushedAt ?? '') ||
            a.fullName.localeCompare(b.fullName, undefined, { sensitivity: 'base' })
    )
    return { repositories, hasMore: pages.some((page) => page.hasMore) }
}

export async function readGitHubConnection(caller: PostHogToolCaller): Promise<GitHubConnection> {
    try {
        const integrations = toolJson(await caller('integrations-list', { kind: 'github' }, 'read'))
        if (integrations === undefined) {
            return 'failed'
        }
        return parseGitHubIntegrationIds(integrations).length > 0 ? 'connected' : 'not_connected'
    } catch {
        return 'failed'
    }
}

export async function loadRepositories(caller: PostHogToolCaller): Promise<RepositoryLoad> {
    try {
        const integrations = toolJson(await caller('integrations-list', { kind: 'github' }, 'read'))
        if (integrations === undefined) {
            return { state: 'failed', reason: 'error' }
        }
        const integrationIds = parseGitHubIntegrationIds(integrations)
        if (integrationIds.length === 0) {
            return { state: 'failed', reason: 'no_connection' }
        }
        const page = await searchRepositories(caller, integrationIds, '')
        if (!page) {
            return { state: 'failed', reason: 'error' }
        }
        return page.repositories.length === 0 && !page.hasMore
            ? { state: 'failed', reason: 'no_repositories' }
            : { state: 'ready', integrationIds, page }
    } catch (error) {
        return { state: 'failed', reason: hostCannotCallTools(error) ? 'unsupported' : 'error' }
    }
}

export async function searchRepositories(
    caller: PostHogToolCaller,
    integrationIds: number[],
    search: string
): Promise<RepositoryPage | null> {
    const answers = await Promise.allSettled(
        integrationIds.map((id) =>
            caller(
                'integrations-github-repos-retrieve',
                { id, limit: REPOSITORY_PAGE_SIZE, compact: false, ...(search ? { search } : {}) },
                'read'
            )
        )
    )
    const pages = answers.flatMap((answer) => {
        const page = answer.status === 'fulfilled' ? parseRepositoryPage(toolJson(answer.value)) : null
        return page ? [page] : []
    })
    return pages.length > 0 ? mergeRepositoryPages(pages) : null
}

// The setup agent runs in the chat's active project and installs its token, so a page that shows another project would
// get a pull request for the wrong one. Without a project ID, `home` answers for that active project.
export async function checkChatProject(
    app: Pick<App, 'callServerTool'>,
    projectId: number,
    conversationId: string | null
): Promise<ChatProjectCheck> {
    try {
        const result = await app.callServerTool(homeCall(null, conversationId), { timeout: CHAT_PROJECT_TIMEOUT_MS })
        const home = result.isError ? null : parseToolResultContent<HomeResult>(result.structuredContent, result._meta)
        if (home?.state !== 'ready') {
            return { state: 'unknown' }
        }
        return home.project_id === projectId
            ? { state: 'same' }
            : { state: 'other', project: { id: home.project_id, name: home.project_name } }
    } catch {
        return { state: 'unknown' }
    }
}

export async function startSetupAgent(
    caller: PostHogToolCaller,
    checkProject: () => Promise<ChatProjectCheck>,
    repository: string,
    idempotencyKey: string
): Promise<SetupAgentStart> {
    const project = await checkProject()
    if (project.state === 'other') {
        return { state: 'other_project', chatProject: project.project }
    }
    if (project.state === 'unknown') {
        return { state: 'project_unconfirmed' }
    }
    try {
        const result = await caller('wizard-install-start', { repository, idempotency_key: idempotencyKey }, 'write')
        const started = parseInstallStart(toolJson(result))
        return started ? { state: 'started', ...started } : { state: 'failed', detail: toolErrorDetail(result) }
    } catch (error) {
        return hostCannotCallTools(error) ? { state: 'unsupported' } : { state: 'failed', detail: null }
    }
}

export function setupAgentStarter(
    caller: PostHogToolCaller,
    checkProject: () => Promise<ChatProjectCheck>,
    newKey: () => string = newIdempotencyKey
): (repository: string) => Promise<SetupAgentStart> {
    let pending: { repository: string; key: string } | null = null
    return async (repository) => {
        if (pending?.repository !== repository) {
            pending = { repository, key: newKey() }
        }
        const outcome = await startSetupAgent(caller, checkProject, repository, pending.key)
        if (outcome.state === 'started') {
            pending = null
        }
        return outcome
    }
}

export function parseInstallStart(json: unknown): { runId: string; url: string | null } | null {
    if (!isRecord(json) || typeof json.run_id !== 'string' || !json.run_id) {
        return null
    }
    return { runId: json.run_id, url: stringOrNull(json.url) }
}

export function parseInstallStatus(json: unknown): SetupAgentStatus | null {
    if (!isRecord(json) || typeof json.status !== 'string') {
        return null
    }
    const tasks = Array.isArray(json.tasks)
        ? json.tasks.flatMap((task): SetupAgentTask[] =>
              isRecord(task) && typeof task.name === 'string' && typeof task.status === 'string'
                  ? [{ name: task.name, status: task.status }]
                  : []
          )
        : []
    return {
        status: json.status,
        stage: typeof json.stage === 'string' && STAGES.has(json.stage) ? (json.stage as SetupAgentStage) : null,
        errorCode: stringOrNull(json.error_code),
        pullRequestUrl: stringOrNull(json.pull_request_url),
        tasks,
    }
}

// The pull request link wins over the lifecycle status: the run can still be finishing up after it opens the
// pull request, and the link is all the person needs.
export function setupAgentOutcome(status: SetupAgentStatus): SetupAgentOutcome {
    if (status.pullRequestUrl) {
        return 'pull_request'
    }
    switch (status.status) {
        case 'created':
        case 'running':
            return 'running'
        case 'completed':
            return 'no_changes'
        case 'cancelled':
            return 'cancelled'
        default:
            return 'failed'
    }
}

export function setupAgentPollStep(answer: SetupAgentPollAnswer, failures: number): SetupAgentPollStep {
    if ('error' in answer && hostCannotCallTools(answer.error)) {
        return { state: 'stopped', reason: 'unsupported' }
    }
    const status = 'json' in answer ? parseInstallStatus(answer.json) : null
    if (status) {
        return setupAgentOutcome(status) === 'running'
            ? { state: 'polling', failures: 0, status }
            : { state: 'finished', status }
    }
    return failures + 1 >= MAX_FAILED_POLLS
        ? { state: 'stopped', reason: 'errors' }
        : { state: 'polling', failures: failures + 1, status: null }
}

export function preselectedRepository(page: RepositoryPage): string | null {
    const [only, ...others] = page.repositories
    return only?.canPush && others.length === 0 ? only.fullName : null
}

export function newIdempotencyKey(): string {
    if (typeof crypto.randomUUID === 'function') {
        return crypto.randomUUID()
    }
    const bytes = crypto.getRandomValues(new Uint8Array(16))
    return Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('')
}
