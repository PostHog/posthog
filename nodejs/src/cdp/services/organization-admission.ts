import { DateTime } from 'luxon'
import { QueryResult, QueryResultRow, escapeLiteral } from 'pg'
import { Counter } from 'prom-client'

import { PostgresRouter, PostgresUse } from '~/common/utils/db/postgres'
import { LazyLoader } from '~/common/utils/lazy-loader'
import { logger } from '~/common/utils/logger'
import { isValidTeamId } from '~/common/utils/team-manager'
import { Team } from '~/types'

import { CyclotronJobInvocationHogFunction, CyclotronJobInvocationResult } from '../types'
import { createInvocationResult } from '../utils/invocation-utils'

export type DeactivatedOrganizationsMode = 'off' | 'shadow' | 'enforce'

export type AdmissionStage = 'hog_function_trigger' | 'hog_flow_trigger' | 'hog_function_dispatch' | 'hog_flow_dispatch'

const deactivatedOrganizationWork = new Counter({
    name: 'cdp_deactivated_organization_work_total',
    help: 'Events and invocations of an organization whose is_active is false. Shadow mode runs them as before, and enforce mode skips them.',
    labelNames: ['stage'],
})

const deactivatedOrganizationCountSkipped = new Counter({
    name: 'cdp_deactivated_organization_count_skipped_total',
    help: 'Events and invocations left unchecked. In shadow mode the lookup of an earlier batch of the same stage was still running, or their own lookup failed. In enforce mode the snapshot of deactivated teams was missing or older than its age limit, so they ran.',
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
const DEACTIVATED_TEAMS_QUERY_TAG = '/* nodejs:fetch-deactivated-teams */'
const SHADOW_LOOKUP_TIMEOUT_MS = 5_000
const CLIENT_DEADLINE_MARGIN_MS = 1_000
const LOOKUP_LOCK_TIMEOUT_MS = 100
const MIN_LOOKUP_TIMEOUT_MS = 100
const MAX_LOOKUP_TIMEOUT_MS = 60_000
export const SNAPSHOT_MAX_AGE_MS = 5_000
export const SNAPSHOT_REFRESH_MS = 2_000
export const DEACTIVATED_RUN_CANCELED = 'Run canceled: the organization is deactivated'

export class DeactivatedOrganizationError extends Error {
    constructor() {
        super(DEACTIVATED_RUN_CANCELED)
        this.name = 'DeactivatedOrganizationError'
    }
}

type Watcher = { teamId: number; stage: AdmissionStage; controller: AbortController }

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
        mode === 'off' ? postgres : postgres.withConnectionTimeout(SHADOW_LOOKUP_TIMEOUT_MS),
        lookupTimeoutMs
    )
}

export class OrganizationAdmission {
    private inFlight = new Map<AdmissionStage, Promise<void>>()
    private organizationActive: LazyLoader<boolean>
    private snapshot: { deactivatedTeamIds: Set<number>; takenAt: number } | undefined
    private refreshing: Promise<void> | undefined
    private refreshTimer: NodeJS.Timeout | undefined
    private watchers = new Set<Watcher>()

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

    public async start(): Promise<void> {
        if (this.mode !== 'enforce' || this.refreshTimer) {
            return
        }
        this.refreshTimer = setInterval(() => void this.refreshSnapshot(), SNAPSHOT_REFRESH_MS).unref()
        await this.refreshSnapshot()
    }

    public async stop(): Promise<void> {
        clearInterval(this.refreshTimer)
        this.refreshTimer = undefined
        await this.refreshing
    }

    public refreshSnapshot(): Promise<void> {
        this.refreshing ??= this.loadSnapshot().finally(() => (this.refreshing = undefined))
        return this.refreshing
    }

    public cancels(teamId: number, stage: AdmissionStage): boolean {
        return this.skips(this.deactivatedTeams([teamId], stage).has(teamId), stage)
    }

    public canceledRun(
        invocation: CyclotronJobInvocationHogFunction,
        stage: AdmissionStage = 'hog_function_dispatch'
    ): CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction> | undefined {
        if (!this.cancels(invocation.teamId, stage)) {
            return
        }
        const result = createInvocationResult<CyclotronJobInvocationHogFunction>(invocation, {}, { finished: true })
        result.canceled = true
        result.logs.push({ level: 'info', timestamp: DateTime.now(), message: DEACTIVATED_RUN_CANCELED })
        return result
    }

    public admit(
        invocation: CyclotronJobInvocationHogFunction,
        stage: AdmissionStage = 'hog_function_dispatch'
    ): { canceled?: CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction>; warehouseWritesOnly: boolean } {
        const canceled = this.canceledRun(invocation, stage)
        const warehouseWritesOnly =
            !!canceled &&
            invocation.hogFunction.type === 'warehouse_source_webhook' &&
            stage === 'hog_function_dispatch'
        return warehouseWritesOnly ? { warehouseWritesOnly } : { canceled, warehouseWritesOnly }
    }

    /**
     * A signal that aborts with a DeactivatedOrganizationError once a snapshot shows the team deactivated, so work
     * that waits on lookups or the VM sees a deactivation at the checks it already makes for its deadline. It never
     * aborts outside enforce mode. Release it when the work ends.
     */
    public watch(teamId: number, stage: AdmissionStage): { signal: AbortSignal; release: () => void } {
        const controller = new AbortController()
        if (this.mode !== 'enforce') {
            return { signal: controller.signal, release: () => undefined }
        }
        if (this.cancels(teamId, stage)) {
            controller.abort(new DeactivatedOrganizationError())
            return { signal: controller.signal, release: () => undefined }
        }
        const watcher = { teamId, stage, controller }
        this.watchers.add(watcher)
        return { signal: controller.signal, release: () => this.watchers.delete(watcher) }
    }

    private abortDeactivatedWatchers(deactivatedTeamIds: Set<number>): void {
        for (const watcher of this.watchers) {
            if (deactivatedTeamIds.has(watcher.teamId)) {
                this.watchers.delete(watcher)
                this.skips(true, watcher.stage)
                watcher.controller.abort(new DeactivatedOrganizationError())
            }
        }
    }

    private skips(deactivated: boolean, stage: AdmissionStage): boolean {
        if (this.mode !== 'enforce' || !deactivated) {
            return false
        }
        deactivatedOrganizationWork.labels({ stage }).inc()
        return true
    }

    public admitted<T>(items: T[], teamIdOf: (item: T) => number, stage: AdmissionStage): T[] {
        if (this.mode !== 'enforce') {
            this.count(items, teamIdOf, stage)
            return items
        }
        const deactivated = this.deactivatedTeams(items.map(teamIdOf), stage)
        return items.filter((item) => !this.skips(deactivated.has(teamIdOf(item)), stage))
    }

    public deactivatedTeams(teamIds: number[], stage: AdmissionStage): Set<number> {
        const validTeamIds = teamIds.filter(isValidTeamId)
        if (this.mode !== 'enforce' || !validTeamIds.length) {
            return new Set()
        }
        const snapshot = this.snapshot
        const age = snapshot ? performance.now() - snapshot.takenAt : Infinity
        if (!snapshot || age > SNAPSHOT_MAX_AGE_MS) {
            deactivatedOrganizationCountSkipped.inc({ stage }, validTeamIds.length)
            return new Set()
        }
        return new Set(validTeamIds.filter((teamId) => snapshot.deactivatedTeamIds.has(teamId)))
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

    private async loadSnapshot(): Promise<void> {
        const takenAt = performance.now()
        try {
            const rows = await this.query<{ id: number }>(
                PostgresUse.COMMON_WRITE,
                DEACTIVATED_TEAMS_QUERY_TAG,
                `SELECT t.id FROM posthog_team t
                 WHERE t.organization_id = ANY(ARRAY(SELECT o.id FROM posthog_organization o WHERE NOT o.is_active))`
            )
            this.snapshot = { deactivatedTeamIds: new Set(rows.map((row) => row.id)), takenAt }
            if (performance.now() - takenAt <= SNAPSHOT_MAX_AGE_MS) {
                this.abortDeactivatedWatchers(this.snapshot.deactivatedTeamIds)
            }
        } catch (error) {
            logger.warn('⚠️', 'Could not load the teams of deactivated organizations', { error: String(error) })
        }
    }

    private async fetchOrganizationActive(teamIds: string[]): Promise<Record<string, boolean | null>> {
        const ids = teamIds.map(Number).filter(isValidTeamId)
        const rows = await this.query<{ id: number; is_active: boolean | null }>(
            PostgresUse.COMMON_READ,
            ORGANIZATION_ACTIVE_QUERY_TAG,
            `SELECT t.id, o.is_active FROM posthog_team t
                 JOIN posthog_organization o ON o.id = t.organization_id
                 WHERE t.id = ANY(${escapeLiteral(`{${ids.join(',')}}`)}::int[])`
        )
        const activeByTeam: Record<string, boolean | null> = Object.fromEntries(teamIds.map((teamId) => [teamId, null]))
        rows.forEach((row) => {
            activeByTeam[String(row.id)] = row.is_active
        })
        return activeByTeam
    }

    private async query<T extends QueryResultRow>(use: PostgresUse, tag: string, select: string): Promise<T[]> {
        const client = await this.postgres.connect(use)
        let failure: Error | undefined
        const onClientError = (error: Error): void => {
            failure = error
        }
        client.on('error', onClientError)
        try {
            const lookup = {
                text: `${tag} SET LOCAL lock_timeout = ${LOOKUP_LOCK_TIMEOUT_MS}; SET LOCAL statement_timeout = ${this.lookupTimeoutMs};
                 ${select}`,
                query_timeout: this.lookupTimeoutMs + CLIENT_DEADLINE_MARGIN_MS,
            }
            const results = (await client.query(lookup)) as unknown as QueryResult<T>[]
            return results[results.length - 1].rows
        } catch (error) {
            failure ??= error as Error
            throw error
        } finally {
            client.removeListener('error', onClientError)
            client.release(failure ?? false)
        }
    }
}
