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
    help: 'Events and invocations left unchecked. In shadow mode the lookup of an earlier batch of the same stage was still running, or their own lookup failed. In enforce mode their lookup failed and their team was not known to be deactivated, so they ran.',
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

export function parseLookupTimeoutMs(value: string): number {
    if (!/^\d+$/.test(value.trim())) {
        throw new Error(lookupTimeoutError(value))
    }
    return Number(value.trim())
}

const lookupTimeoutError = (value: unknown): string =>
    `CDP_DEACTIVATED_ORGANIZATIONS_LOOKUP_TIMEOUT_MS must be a whole number from ${MIN_LOOKUP_TIMEOUT_MS} to ${MAX_LOOKUP_TIMEOUT_MS}, got "${value}"`

export function createOrganizationAdmission(
    modeValue: string,
    postgres: PostgresRouter,
    lookupTimeoutMs = DEFAULT_LOOKUP_TIMEOUT_MS
): OrganizationAdmission {
    const mode = parseDeactivatedOrganizationsMode(modeValue)
    return new OrganizationAdmission(
        mode,
        mode === 'off' ? postgres : postgres.withConnectionTimeout(LOOKUP_CONNECTION_TIMEOUT_MS),
        lookupTimeoutMs
    )
}

export class OrganizationAdmission {
    private inFlight = new Map<AdmissionStage, Promise<void>>()
    private organizationActive: LazyLoader<boolean>
    private knownDeactivatedTeamIds = new Set<string>()

    constructor(
        public readonly mode: DeactivatedOrganizationsMode,
        private postgres: PostgresRouter,
        private lookupTimeoutMs = DEFAULT_LOOKUP_TIMEOUT_MS
    ) {
        if (
            !Number.isInteger(lookupTimeoutMs) ||
            lookupTimeoutMs < MIN_LOOKUP_TIMEOUT_MS ||
            lookupTimeoutMs > MAX_LOOKUP_TIMEOUT_MS
        ) {
            throw new Error(lookupTimeoutError(lookupTimeoutMs))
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

    public skips(organizationActive: boolean | null | undefined, stage: AdmissionStage): boolean {
        if (this.mode !== 'enforce' || organizationActive !== false) {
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
        const organizationActive = await this.organizationActiveOf(items.map(teamIdOf), stage)
        return items.filter((item) => !this.skips(organizationActive[String(teamIdOf(item))], stage))
    }

    public async organizationActiveOf(
        teamIds: number[],
        stage: AdmissionStage
    ): Promise<Record<string, boolean | null | undefined>> {
        const validTeamIds = teamIds.filter(isValidTeamId)
        if (this.mode !== 'enforce' || !validTeamIds.length) {
            return {}
        }
        try {
            return await this.organizationActive.getMany([...new Set(validTeamIds)].map(String))
        } catch (error) {
            const unchecked = validTeamIds.filter((teamId) => !this.knownDeactivatedTeamIds.has(String(teamId)))
            deactivatedOrganizationCountSkipped.inc({ stage }, unchecked.length)
            logger.warn('⚠️', 'Could not load the teams to check for deactivated organizations', {
                stage,
                unchecked: unchecked.length,
                error: String(error),
            })
            return Object.fromEntries(
                validTeamIds.map((teamId) => [teamId, this.knownDeactivatedTeamIds.has(String(teamId)) ? false : null])
            )
        }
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
        await Promise.all(this.inFlight.values())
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
            this.rememberDeactivated(activeByTeam)
            return activeByTeam
        } catch (error) {
            failure ??= error as Error
            throw error
        } finally {
            client.removeListener('error', onClientError)
            client.release(failure ?? false)
        }
    }

    private rememberDeactivated(activeByTeam: Record<string, boolean | null>): void {
        Object.entries(activeByTeam).forEach(([teamId, active]) =>
            active === false ? this.knownDeactivatedTeamIds.add(teamId) : this.knownDeactivatedTeamIds.delete(teamId)
        )
    }
}
