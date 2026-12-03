import { createHash } from 'node:crypto'
import { z } from 'zod'

import type { RedisLike } from '../cache/RedisCache'
import { guidanceProductStateLookupsTotal } from '../metrics'
import type { ResolvedState } from '../request-state-resolver'

// The tool result waits for guidance, so all lookups of one evaluation share this budget.
const LOOKUP_BUDGET_MS = 300
// A lookup that misses the budget keeps running so that it can fill the cache for the next call.
const BACKGROUND_TIMEOUT_MS = 5_000
const HAS_ISSUES_TTL_SECONDS = 24 * 60 * 60
// Short, because the answer changes when a project sends its first exception.
const NO_ISSUES_TTL_SECONDS = 10 * 60

const issuesExistSchema = z.object({ exists: z.boolean() })
const hasLogsSchema = z.object({ hasLogs: z.boolean() })
const hasSpansSchema = z.object({ hasSpans: z.boolean() })

// Every read returns `undefined` when the answer is unknown, so a failure never fails the tool call.
export class GuidanceProductState {
    private deadlineAt: number | undefined
    private ingestedData: Promise<boolean | undefined> | undefined
    private errorTrackingIssues: Promise<boolean | undefined> | undefined
    private logs: Promise<boolean | undefined> | undefined
    private spans: Promise<boolean | undefined> | undefined
    private sessionRecordingEnabled: Promise<boolean | undefined> | undefined

    constructor(
        private readonly redis: RedisLike,
        private readonly state: ResolvedState
    ) {}

    hasIngestedData(): Promise<boolean | undefined> {
        this.ingestedData ??= this.withinBudget('ingested_data', () => this.readIngestedData())
        return this.ingestedData
    }

    isSessionRecordingEnabled(): Promise<boolean | undefined> {
        this.sessionRecordingEnabled ??= this.withinBudget('session_recording_enabled', async () => {
            const project = await this.state.context.stateManager.getCachedOrFetchProject()
            return project?.session_recording_opt_in ?? undefined
        })
        return this.sessionRecordingEnabled
    }

    hasLogs(): Promise<boolean | undefined> {
        this.logs ??= this.withinBudget('logs', () =>
            this.readProjectHas('logs', 'logs/has_logs/', (response) => hasLogsSchema.parse(response).hasLogs)
        )
        return this.logs
    }

    hasSpans(): Promise<boolean | undefined> {
        this.spans ??= this.withinBudget('spans', () =>
            this.readProjectHas(
                'spans',
                'tracing/spans/has_spans/',
                (response) => hasSpansSchema.parse(response).hasSpans
            )
        )
        return this.spans
    }

    hasErrorTrackingIssues(): Promise<boolean | undefined> {
        this.errorTrackingIssues ??= this.withinBudget('error_tracking_issues', () =>
            this.readProjectHas(
                'error-tracking-issues',
                'error_tracking/issues/exists/',
                (response) => issuesExistSchema.parse(response).exists
            )
        )
        return this.errorTrackingIssues
    }

    /**
     * A project's app URL, and its project token when it is still the active project and reads
     * within the budget. A call names its project because a concurrent `switch-project` can move
     * the active one while the call runs.
     */
    async project(projectId?: string): Promise<{ id: string; url: string; apiToken: string | undefined }> {
        const { api, stateManager } = this.state.context
        const activeProjectId = await stateManager.getProjectId()
        const id = projectId ?? activeProjectId
        const apiToken =
            id === activeProjectId
                ? await this.withinBudget(
                      'project_token',
                      async () => (await stateManager.getCachedOrFetchProject())?.api_token
                  )
                : undefined
        return { id, url: api.getProjectBaseUrl(id), apiToken: apiToken || undefined }
    }

    private async readIngestedData(): Promise<boolean | undefined> {
        const project = await this.state.context.stateManager.getCachedOrFetchProject()
        return project?.ingested_event
    }

    private async readProjectHas(
        name: string,
        resource: string,
        parse: (response: unknown) => boolean
    ): Promise<boolean> {
        const projectId = await this.state.context.stateManager.getProjectId()
        // A hit skips the API's permission check, so only a caller with the same user and scopes reuses it.
        const caller = createHash('sha256')
            .update(`${this.state.distinctId}|${[...this.state.apiKeyScopes].sort().join(',')}`)
            .digest('base64url')
            .slice(0, 22)
        const key = `mcp:guidance:state:${name}:${projectId}:${caller}`
        const cached = await this.redis.get(key)
        if (cached !== null) {
            return cached === '1'
        }
        const exists = parse(
            await this.state.context.api.request<unknown>({
                method: 'GET',
                path: `/api/projects/${encodeURIComponent(projectId)}/${resource}`,
                timeoutMs: BACKGROUND_TIMEOUT_MS,
                signal: AbortSignal.timeout(BACKGROUND_TIMEOUT_MS),
            })
        )
        const ttl = exists ? HAS_ISSUES_TTL_SECONDS : NO_ISSUES_TTL_SECONDS
        await this.redis.set(key, exists ? '1' : '0', 'EX', ttl).catch(() => undefined)
        return exists
    }

    hasBudgetLeft(): boolean {
        return this.deadlineAt === undefined || Date.now() < this.deadlineAt
    }

    async withinBudget<T>(check: string, read: () => Promise<T>): Promise<T | undefined> {
        this.deadlineAt ??= Date.now() + LOOKUP_BUDGET_MS
        const work = read()
        // After a timeout nothing awaits this promise, so its rejection needs its own handler.
        work.catch(() => undefined)
        let timer: ReturnType<typeof setTimeout> | undefined
        const timedOut = new Promise<'timeout'>((resolve) => {
            timer = setTimeout(() => resolve('timeout'), Math.max(0, this.deadlineAt! - Date.now()))
        })
        try {
            const outcome = await Promise.race([work.then((value) => ({ value })), timedOut])
            guidanceProductStateLookupsTotal.inc({ check, result: outcome === 'timeout' ? 'timeout' : 'answered' })
            return outcome === 'timeout' ? undefined : outcome.value
        } catch {
            guidanceProductStateLookupsTotal.inc({ check, result: 'error' })
            return undefined
        } finally {
            clearTimeout(timer)
        }
    }
}
