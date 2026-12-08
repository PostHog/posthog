import { PostgresRouter, PostgresUse } from '~/common/utils/db/postgres'
import { DEFAULT_LOADER_RETRY, LazyLoader } from '~/common/utils/lazy-loader'

type RequiredPushAppRow = { team_id: number; app_id: string }

export class PushDeviceBindingRequirementsService {
    private cachedRequiredApps: LazyLoader<Set<string>>

    constructor(private postgres: Pick<PostgresRouter, 'query'>) {
        this.cachedRequiredApps = new LazyLoader({
            name: 'push_device_binding_requirements',
            refreshAgeMs: 60_000,
            refreshJitterMs: 10_000,
            loaderRetry: DEFAULT_LOADER_RETRY,
            loader: async (teamIds) => await this.fetchRequiredApps(teamIds.map(Number), PostgresUse.COMMON_READ),
        })
    }

    public async requiresDeviceBinding(
        teamId: number,
        appIdentifier: string,
        { fromPrimary }: { fromPrimary: boolean }
    ): Promise<boolean> {
        const requiredApps = fromPrimary
            ? (await this.fetchRequiredApps([teamId], PostgresUse.COMMON_WRITE))[String(teamId)]
            : await this.cachedRequiredApps.get(String(teamId))
        return requiredApps?.has(appIdentifier) ?? false
    }

    private async fetchRequiredApps(teamIds: number[], use: PostgresUse): Promise<Record<string, Set<string>>> {
        const { rows } = await this.postgres.query<RequiredPushAppRow>(
            use,
            `SELECT team_id, app_id FROM (
                 SELECT team_id,
                        CASE kind WHEN 'firebase' THEN config->>'project_id' ELSE config->>'bundle_id' END AS app_id
                 FROM posthog_integration
                 WHERE team_id = ANY($1)
                   AND kind IN ('firebase', 'apns')
                   AND config->>'push_identity_verification' = 'required'
             ) required_channels
             WHERE app_id IS NOT NULL`,
            [teamIds],
            'fetchPushAppsRequiringDeviceBinding'
        )
        const requiredApps: Record<string, Set<string>> = Object.fromEntries(
            teamIds.map((teamId) => [String(teamId), new Set<string>()])
        )
        for (const row of rows) {
            requiredApps[String(row.team_id)]?.add(row.app_id)
        }
        return requiredApps
    }
}
