import { Counter } from 'prom-client'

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

export function parseDeactivatedOrganizationsMode(value: string): DeactivatedOrganizationsMode {
    const mode = value.trim().toLowerCase()
    if (mode !== 'off' && mode !== 'shadow') {
        throw new Error(`CDP_DEACTIVATED_ORGANIZATIONS_MODE must be off or shadow, got "${value}"`)
    }
    return mode
}

export class OrganizationAdmission {
    private pending = new Set<Promise<void>>()

    constructor(
        public readonly mode: DeactivatedOrganizationsMode,
        private teamManager: Pick<TeamManager, 'getTeams'>
    ) {}

    public countTeam(team: Pick<Team, 'organization_active'> | null, stage: AdmissionStage): void {
        if (this.mode === 'shadow' && team?.organization_active === false) {
            deactivatedOrganizationWork.labels({ stage }).inc()
        }
    }

    public count(teamIds: number[], stage: AdmissionStage): void {
        if (this.mode === 'off' || !teamIds.length) {
            return
        }
        const counting = this.countLoaded(teamIds, stage).finally(() => this.pending.delete(counting))
        this.pending.add(counting)
    }

    public async settled(): Promise<void> {
        await Promise.all(this.pending)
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
