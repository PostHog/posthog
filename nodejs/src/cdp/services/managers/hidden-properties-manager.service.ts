import { PostgresRouter, PostgresUse } from '~/common/utils/db/postgres'
import { DEFAULT_LOADER_RETRY, LazyLoader } from '~/common/utils/lazy-loader'
import { logger } from '~/common/utils/logger'
import { PubSub } from '~/common/utils/pubsub'
import { TeamManager, validTeamIds } from '~/common/utils/team-manager'

import { Team } from '../../../types'
import { HiddenPropertiesStripper, HiddenProperty } from '../../utils/hidden-properties'

const PROPERTY_ACCESS_CONTROL_FEATURE = 'property_access_control'

/**
 * Loads the properties that property access rules hide in each project, so destinations that may not
 * receive them get the same data that queries show a member without access.
 *
 * Mirrors `get_hidden_properties_for_team` in `products/access_control/backend/property_access_control.py`.
 */
export class HiddenPropertiesManagerService {
    private lazyLoader: LazyLoader<HiddenProperty[]>

    constructor(
        private postgres: PostgresRouter,
        pubSub: PubSub,
        private teamManager: TeamManager
    ) {
        this.lazyLoader = new LazyLoader({
            name: 'hidden_properties_manager',
            loader: async (teamIds) => await this.fetchHiddenProperties(teamIds),
            loaderRetry: DEFAULT_LOADER_RETRY,
            // Django publishes a reload when a rule changes, so this only bounds a missed message.
            refreshAgeMs: 5 * 60 * 1000,
        })

        pubSub.on<{ teamId: Team['id'] }>('reload-hidden-properties', ({ teamId }) => {
            logger.debug('⚡', '[PubSub] Reloading hidden properties', { teamId })
            this.lazyLoader.markForRefresh(teamId.toString())
        })
    }

    /** A stripper per team. Teams without the feature, or without rules, strip nothing. */
    public async getStrippers(teamIds: Team['id'][]): Promise<Record<Team['id'], HiddenPropertiesStripper>> {
        const uniqueTeamIds = [...new Set(teamIds)]
        const [teams, hidden] = await Promise.all([
            this.teamManager.getTeams(uniqueTeamIds),
            this.lazyLoader.getMany(uniqueTeamIds.map(String)),
        ])

        return Object.fromEntries(
            uniqueTeamIds.map((teamId) => {
                const team = teams[String(teamId)]
                const enabled = team?.available_features.includes(PROPERTY_ACCESS_CONTROL_FEATURE) ?? false
                const properties = enabled ? (hidden[String(teamId)] ?? []) : []
                return [
                    teamId,
                    new HiddenPropertiesStripper(properties, {
                        person_display_name_properties: team?.person_display_name_properties ?? null,
                    }),
                ]
            })
        )
    }

    public async getStripper(teamId: Team['id']): Promise<HiddenPropertiesStripper> {
        return (await this.getStrippers([teamId]))[teamId]
    }

    private async fetchHiddenProperties(teamIds: string[]): Promise<Record<string, HiddenProperty[]>> {
        const ids = validTeamIds(teamIds)
        const response = await this.postgres.query<HiddenProperty & { team_id: number }>(
            PostgresUse.COMMON_READ,
            `SELECT DISTINCT pac.team_id, pd.name, pd.type, pd.group_type_index
            FROM access_control_propertyaccesscontrol pac
            JOIN posthog_propertydefinition pd ON pd.id = pac.property_definition_id
            WHERE pac.team_id = ANY($1) AND pac.access_level NOT IN ('read_write', 'read')`,
            [ids],
            'fetchHiddenProperties'
        )

        const result: Record<string, HiddenProperty[]> = Object.fromEntries(ids.map((id) => [String(id), []]))
        for (const { team_id, name, type, group_type_index } of response.rows) {
            result[String(team_id)].push({ name, type, group_type_index })
        }
        return result
    }
}
