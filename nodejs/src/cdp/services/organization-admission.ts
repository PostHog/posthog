import { Counter } from 'prom-client'

import { PostgresRouter } from '~/common/utils/db/postgres'
import { logger } from '~/common/utils/logger'
import { TeamManager } from '~/common/utils/team-manager'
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
    help: 'Events and invocations left uncounted in shadow mode because the team lookup of an earlier batch of the same stage was still running.',
    labelNames: ['stage'],
})

export function parseDeactivatedOrganizationsMode(value: string): DeactivatedOrganizationsMode {
    const mode = value.trim().toLowerCase()
    if (mode !== 'off' && mode !== 'shadow') {
        throw new Error(`CDP_DEACTIVATED_ORGANIZATIONS_MODE must be off or shadow, got "${value}"`)
    }
    return mode
}

const SHADOW_LOOKUP_CONNECTION_TIMEOUT_MS = 5_000

export function createOrganizationAdmission(modeValue: string, postgres: PostgresRouter): OrganizationAdmission {
    const mode = parseDeactivatedOrganizationsMode(modeValue)
    const lookupPostgres =
        mode === 'shadow' ? postgres.withConnectionTimeout(SHADOW_LOOKUP_CONNECTION_TIMEOUT_MS) : postgres
    return new OrganizationAdmission(mode, new TeamManager(lookupPostgres))
}

export class OrganizationAdmission {
    private inFlight = new Map<AdmissionStage, Promise<void>>()

    constructor(
        public readonly mode: DeactivatedOrganizationsMode,
        private teamManager: Pick<TeamManager, 'getTeams'>
    ) {}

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
        const counting = this.countLoaded(items.map(teamIdOf), stage).finally(() => this.inFlight.delete(stage))
        this.inFlight.set(stage, counting)
    }

    public async settled(): Promise<void> {
        await Promise.all(this.inFlight.values())
    }

    private async countLoaded(teamIds: number[], stage: AdmissionStage): Promise<void> {
        try {
            const teams = await this.teamManager.getTeams([...new Set(teamIds)])
            teamIds.forEach((teamId) => this.countTeam(teams[String(teamId)] ?? null, stage))
        } catch (error) {
            logger.warn('⚠️', 'Could not load the teams to count work of deactivated organizations', {
                error: String(error),
            })
        }
    }
}
