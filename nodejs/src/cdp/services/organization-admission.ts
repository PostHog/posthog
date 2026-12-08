import { QueryResult, escapeLiteral } from 'pg'
import { Counter } from 'prom-client'

import { PostgresRouter, PostgresUse } from '~/common/utils/db/postgres'
import { LazyLoader } from '~/common/utils/lazy-loader'
import { logger } from '~/common/utils/logger'
import { isValidTeamId } from '~/common/utils/team-manager'
import { Team } from '~/types'

export type DeactivatedOrganizationsMode = 'off' | 'shadow' | 'enforce'

export type AdmissionStage = 'hog_function_trigger' | 'hog_flow_trigger' | 'hog_function_dispatch' | 'hog_flow_dispatch'

const deactivatedOrganizationWork = new Counter({
    name: 'cdp_deactivated_organization_work_total',
    help: 'Events and invocations of an organization whose is_active is false. Shadow mode runs them as before, and enforce mode skips them.',
    labelNames: ['stage'],
})

const deactivatedOrganizationCountSkipped = new Counter({
    name: 'cdp_deactivated_organization_count_skipped_total',
    help: 'Events and invocations left unchecked. In shadow mode the lookup of an earlier batch of the same stage was still running, or their own lookup failed. In enforce mode no fresh answer came within the admission budget, so they ran.',
    labelNames: ['stage'],
})

export function parseDeactivatedOrganizationsMode(value: string): DeactivatedOrganizationsMode {
    const mode = value.trim().toLowerCase()
    if (mode !== 'off' && mode !== 'shadow' && mode !== 'enforce') {
        throw new Error(`CDP_DEACTIVATED_ORGANIZATIONS_MODE must be off, shadow or enforce, got "${value}"`)
    }
    return mode
}

export const ORGANIZATION_ACTIVE_QUERY_TAG = '/* nodejs:fetch-organization-active */'
const LOOKUP_CONNECTION_TIMEOUT_MS = 5_000
const DEFAULT_LOOKUP_TIMEOUT_MS = 5_000
const CLIENT_DEADLINE_MARGIN_MS = 1_000
const LOOKUP_LOCK_TIMEOUT_MS = 100
const MIN_LOOKUP_TIMEOUT_MS = 100
const MAX_LOOKUP_TIMEOUT_MS = 60_000
const DEFAULT_ADMISSION_BUDGET_MS = 250
const MIN_ADMISSION_BUDGET_MS = 10
const MAX_ADMISSION_BUDGET_MS = 10_000
export const DEACTIVATED_ANSWER_FRESH_MS = 5_000
export const ACTIVE_ANSWER_FRESH_MS = 2 * 60 * 1000
export const LOOKUP_COOLDOWN_MS = 10_000

export function parseLookupTimeoutMs(value: string): number {
    return parseWholeNumber(value, lookupTimeoutError)
}

export function parseAdmissionBudgetMs(value: string): number {
    return parseWholeNumber(value, admissionBudgetError)
}

function parseWholeNumber(value: string, error: (value: unknown) => string): number {
    if (!/^\d+$/.test(value.trim())) {
        throw new Error(error(value))
    }
    return Number(value.trim())
}

const lookupTimeoutError = (value: unknown): string =>
    `CDP_DEACTIVATED_ORGANIZATIONS_LOOKUP_TIMEOUT_MS must be a whole number from ${MIN_LOOKUP_TIMEOUT_MS} to ${MAX_LOOKUP_TIMEOUT_MS}, got "${value}"`

const admissionBudgetError = (value: unknown): string =>
    `CDP_DEACTIVATED_ORGANIZATIONS_ADMISSION_BUDGET_MS must be a whole number from ${MIN_ADMISSION_BUDGET_MS} to ${MAX_ADMISSION_BUDGET_MS}, got "${value}"`

const withinRange = (value: number, min: number, max: number): boolean =>
    Number.isInteger(value) && value >= min && value <= max

type Answer = { active: boolean | null; answeredAt: number }

export function createOrganizationAdmission(
    modeValue: string,
    postgres: PostgresRouter,
    lookupTimeoutMs = DEFAULT_LOOKUP_TIMEOUT_MS,
    admissionBudgetMs = DEFAULT_ADMISSION_BUDGET_MS
): OrganizationAdmission {
    const mode = parseDeactivatedOrganizationsMode(modeValue)
    return new OrganizationAdmission(
        mode,
        mode === 'off' ? postgres : postgres.withConnectionTimeout(LOOKUP_CONNECTION_TIMEOUT_MS),
        lookupTimeoutMs,
        admissionBudgetMs
    )
}

export class OrganizationAdmission {
    private inFlight = new Map<AdmissionStage, Promise<void>>()
    private organizationActive: LazyLoader<boolean>
    private answers = new Map<number, Answer>()
    private loading = new Map<number, Promise<void>>()
    private lookupsPausedUntil = 0
    private nextForgetAt = 0

    constructor(
        public readonly mode: DeactivatedOrganizationsMode,
        private postgres: PostgresRouter,
        private lookupTimeoutMs = DEFAULT_LOOKUP_TIMEOUT_MS,
        private admissionBudgetMs = DEFAULT_ADMISSION_BUDGET_MS
    ) {
        if (!withinRange(lookupTimeoutMs, MIN_LOOKUP_TIMEOUT_MS, MAX_LOOKUP_TIMEOUT_MS)) {
            throw new Error(lookupTimeoutError(lookupTimeoutMs))
        }
        if (!withinRange(admissionBudgetMs, MIN_ADMISSION_BUDGET_MS, MAX_ADMISSION_BUDGET_MS)) {
            throw new Error(admissionBudgetError(admissionBudgetMs))
        }
        this.organizationActive = new LazyLoader({
            name: 'OrganizationAdmission',
            refreshAgeMs: 2 * 60 * 1000,
            refreshJitterMs: 30 * 1000,
            loader: (teamIds) => this.fetchOrganizationActive(teamIds),
        })
    }

    public countTeam(team: Pick<Team, 'organization_active'> | null, stage: AdmissionStage): void {
        if (this.mode === 'shadow' && team?.organization_active === false) {
            deactivatedOrganizationWork.labels({ stage }).inc()
        }
    }

    public skips(deactivated: boolean, stage: AdmissionStage): boolean {
        if (this.mode !== 'enforce' || !deactivated) {
            return false
        }
        deactivatedOrganizationWork.labels({ stage }).inc()
        return true
    }

    public async admitted<T>(items: T[], teamIdOf: (item: T) => number, stage: AdmissionStage): Promise<T[]> {
        if (this.mode !== 'enforce') {
            this.count(items, teamIdOf, stage)
            return items
        }
        const deactivated = await this.deactivatedTeams(items.map(teamIdOf), stage)
        return items.filter((item) => !this.skips(deactivated.has(teamIdOf(item)), stage))
    }

    public async deactivatedTeams(teamIds: number[], stage: AdmissionStage): Promise<Set<number>> {
        const validTeamIds = teamIds.filter(isValidTeamId)
        if (this.mode !== 'enforce' || !validTeamIds.length) {
            return new Set()
        }
        const now = Date.now()
        this.forgetOldAnswers(now)
        const unique = [...new Set(validTeamIds)]
        const unanswered = unique.filter((teamId) => !this.hasUsableAnswer(teamId, now))
        const staleActive = unique.filter((teamId) => this.isStaleActive(teamId, now))
        const lookup = this.lookUp([...unanswered, ...staleActive])
        if (unanswered.length) {
            await this.within(this.admissionBudgetMs, lookup)
        }
        const answeredAt = Date.now()
        const waitedFor = new Set(unanswered)
        const unchecked = validTeamIds.filter(
            (teamId) => waitedFor.has(teamId) && !this.hasFreshAnswer(teamId, answeredAt)
        )
        if (unchecked.length) {
            deactivatedOrganizationCountSkipped.inc({ stage }, unchecked.length)
        }
        return new Set(unique.filter((teamId) => this.isFreshlyDeactivated(teamId, answeredAt)))
    }

    public count<T>(items: T[], teamIdOf: (item: T) => number, stage: AdmissionStage): void {
        if (this.mode !== 'shadow') {
            return
        }
        const teamIds = items.map(teamIdOf).filter(isValidTeamId)
        if (!teamIds.length) {
            return
        }
        if (this.inFlight.has(stage)) {
            deactivatedOrganizationCountSkipped.labels({ stage }).inc(teamIds.length)
            return
        }
        const counting = this.countLoaded(teamIds, stage).finally(() => this.inFlight.delete(stage))
        this.inFlight.set(stage, counting)
    }

    public async settled(): Promise<void> {
        await Promise.all([...this.inFlight.values(), ...this.loading.values()])
    }

    private isFreshlyDeactivated(teamId: number, now: number): boolean {
        const answer = this.answers.get(teamId)
        return answer?.active === false && now - answer.answeredAt <= DEACTIVATED_ANSWER_FRESH_MS
    }

    private isFreshlyActive(teamId: number, now: number): boolean {
        const answer = this.answers.get(teamId)
        return answer !== undefined && answer.active !== false && now - answer.answeredAt <= ACTIVE_ANSWER_FRESH_MS
    }

    private isStaleActive(teamId: number, now: number): boolean {
        const answer = this.answers.get(teamId)
        return answer !== undefined && answer.active !== false && !this.isFreshlyActive(teamId, now)
    }

    private hasFreshAnswer(teamId: number, now: number): boolean {
        return this.isFreshlyDeactivated(teamId, now) || this.isFreshlyActive(teamId, now)
    }

    private hasUsableAnswer(teamId: number, now: number): boolean {
        return this.hasFreshAnswer(teamId, now) || this.isStaleActive(teamId, now)
    }

    private forgetOldAnswers(now: number): void {
        if (now < this.nextForgetAt) {
            return
        }
        this.nextForgetAt = now + ACTIVE_ANSWER_FRESH_MS
        for (const [teamId, answer] of this.answers) {
            if (now - answer.answeredAt > 2 * ACTIVE_ANSWER_FRESH_MS) {
                this.answers.delete(teamId)
            }
        }
    }

    private lookUp(teamIds: number[]): Promise<unknown> {
        const toLoad = teamIds.filter((teamId) => !this.loading.has(teamId))
        if (toLoad.length && Date.now() >= this.lookupsPausedUntil) {
            const loading = this.fetchOrganizationActive(toLoad.map(String))
                .then(
                    (activeByTeam) => {
                        const answeredAt = Date.now()
                        Object.entries(activeByTeam).forEach(([teamId, active]) =>
                            this.answers.set(Number(teamId), { active, answeredAt })
                        )
                    },
                    (error) => {
                        this.lookupsPausedUntil = Date.now() + LOOKUP_COOLDOWN_MS
                        logger.warn('⚠️', 'Could not load the teams to check for deactivated organizations', {
                            teams: toLoad.length,
                            error: String(error),
                        })
                    }
                )
                .finally(() => toLoad.forEach((teamId) => this.loading.delete(teamId)))
            toLoad.forEach((teamId) => this.loading.set(teamId, loading))
        }
        return Promise.all(teamIds.flatMap((teamId) => this.loading.get(teamId) ?? []))
    }

    private async within(budgetMs: number, work: Promise<unknown>): Promise<void> {
        let timer: NodeJS.Timeout | undefined
        await Promise.race([work, new Promise<void>((resolve) => (timer = setTimeout(resolve, budgetMs)))])
        clearTimeout(timer)
    }

    private async countLoaded(teamIds: number[], stage: AdmissionStage): Promise<void> {
        try {
            const active = await this.organizationActive.getMany([...new Set(teamIds)].map(String))
            teamIds.forEach((teamId) => this.countTeam({ organization_active: active[String(teamId)] ?? null }, stage))
        } catch (error) {
            deactivatedOrganizationCountSkipped.inc({ stage }, teamIds.length)
            logger.warn('⚠️', 'Could not load the teams to count work of deactivated organizations', {
                stage,
                uncounted: teamIds.length,
                error: String(error),
            })
        }
    }

    private async fetchOrganizationActive(teamIds: string[]): Promise<Record<string, boolean | null>> {
        const ids = teamIds.map(Number).filter(isValidTeamId)
        const client = await this.postgres.connect(PostgresUse.COMMON_READ)
        let failure: Error | undefined
        const onClientError = (error: Error): void => {
            failure = error
        }
        client.on('error', onClientError)
        try {
            const lookup = {
                text: `${ORGANIZATION_ACTIVE_QUERY_TAG} SET LOCAL lock_timeout = ${LOOKUP_LOCK_TIMEOUT_MS}; SET LOCAL statement_timeout = ${this.lookupTimeoutMs};
                 SELECT t.id, o.is_active FROM posthog_team t
                 JOIN posthog_organization o ON o.id = t.organization_id
                 WHERE t.id = ANY(${escapeLiteral(`{${ids.join(',')}}`)}::int[])`,
                query_timeout: this.lookupTimeoutMs + CLIENT_DEADLINE_MARGIN_MS,
            }
            const results = (await client.query(lookup)) as unknown as QueryResult<{
                id: number
                is_active: boolean | null
            }>[]
            const activeByTeam: Record<string, boolean | null> = Object.fromEntries(
                teamIds.map((teamId) => [teamId, null])
            )
            results[results.length - 1].rows.forEach((row) => {
                activeByTeam[String(row.id)] = row.is_active
            })
            return activeByTeam
        } catch (error) {
            failure ??= error as Error
            throw error
        } finally {
            client.removeListener('error', onClientError)
            client.release(failure ?? false)
        }
    }
}
