import { QueryResult, QueryResultRow } from 'pg'
import { Counter } from 'prom-client'

import { PostgresRouter, PostgresUse } from '~/common/utils/db/postgres'
import { LazyLoader } from '~/common/utils/lazy-loader'
import { logger } from '~/common/utils/logger'
import { isValidTeamId } from '~/common/utils/team-manager'
import { Team } from '~/types'

export type DeactivatedOrganizationsMode = 'off' | 'shadow'

export type AdmissionStage = 'hog_function_trigger' | 'hog_flow_trigger' | 'hog_function_dispatch' | 'hog_flow_dispatch'

const deactivatedOrganizationWork = new Counter({
    name: 'cdp_deactivated_organization_work_total',
    help: 'Events and invocations of an organization whose is_active is false, counted in shadow mode. They run as before.',
    labelNames: ['stage'],
})

const deactivatedOrganizationCountSkipped = new Counter({
    name: 'cdp_deactivated_organization_count_skipped_total',
    help: 'Events and invocations left uncounted in shadow mode because the team lookup of an earlier batch of the same stage was still running, or because their own lookup failed.',
    labelNames: ['stage'],
})

export function parseDeactivatedOrganizationsMode(value: string): DeactivatedOrganizationsMode {
    const mode = value.trim().toLowerCase()
    if (mode !== 'off' && mode !== 'shadow') {
        throw new Error(`CDP_DEACTIVATED_ORGANIZATIONS_MODE must be off or shadow, got "${value}"`)
    }
    return mode
}

export const ORGANIZATION_ACTIVE_QUERY_TAG = '/* nodejs:fetch-organization-active */'
const SHADOW_LOOKUP_TIMEOUT_MS = 5_000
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
    lookupTimeoutMs = SHADOW_LOOKUP_TIMEOUT_MS
): OrganizationAdmission {
    const mode = parseDeactivatedOrganizationsMode(modeValue)
    return new OrganizationAdmission(
        mode,
        mode === 'shadow' ? postgres.withConnectionTimeout(SHADOW_LOOKUP_TIMEOUT_MS) : postgres,
        lookupTimeoutMs
    )
}

export class OrganizationAdmission {
    private inFlight = new Map<AdmissionStage, Promise<void>>()
    private organizationActive: LazyLoader<boolean>

    constructor(
        public readonly mode: DeactivatedOrganizationsMode,
        private postgres: PostgresRouter,
        private lookupTimeoutMs = SHADOW_LOOKUP_TIMEOUT_MS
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

    public count<T>(items: T[], teamIdOf: (item: T) => number, stage: AdmissionStage): void {
        if (this.mode === 'off' || !items.length) {
            return
        }
        if (this.inFlight.has(stage)) {
            deactivatedOrganizationCountSkipped.labels({ stage }).inc(items.length)
            return
        }
        const counting = this.countLoaded(items.map(teamIdOf).filter(isValidTeamId), stage).finally(() =>
            this.inFlight.delete(stage)
        )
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
        const client = await this.postgres.connect(PostgresUse.COMMON_READ)
        const run = <R extends QueryResultRow>(text: string, values?: unknown[]): Promise<QueryResult<R>> => {
            const query = {
                text: `${ORGANIZATION_ACTIVE_QUERY_TAG} ${text}`,
                values,
                query_timeout: this.lookupTimeoutMs + CLIENT_DEADLINE_MARGIN_MS,
            }
            return client.query<R>(query)
        }
        let failure: Error | undefined
        const onClientError = (error: Error): void => {
            failure = error
        }
        client.on('error', onClientError)
        try {
            await run(
                `BEGIN; SET LOCAL lock_timeout = ${LOOKUP_LOCK_TIMEOUT_MS}; SET LOCAL statement_timeout = ${this.lookupTimeoutMs}; SET LOCAL idle_in_transaction_session_timeout = ${this.lookupTimeoutMs}`
            )
            const { rows } = await run<{ id: number; is_active: boolean | null }>(
                `SELECT t.id, o.is_active FROM posthog_team t
                 JOIN posthog_organization o ON o.id = t.organization_id
                 WHERE t.id = ANY($1)`,
                [teamIds.map(Number)]
            )
            await run('COMMIT')
            const activeByTeam: Record<string, boolean | null> = Object.fromEntries(
                teamIds.map((teamId) => [teamId, null])
            )
            rows.forEach((row) => {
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
