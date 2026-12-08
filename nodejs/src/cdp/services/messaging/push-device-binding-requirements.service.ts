import { PostgresRouter, PostgresUse } from '~/common/utils/db/postgres'
import { DEFAULT_LOADER_RETRY, LazyLoader } from '~/common/utils/lazy-loader'

const LOOKUP_TIMEOUT_MS = 2_000

type RequiredPushAppRow = { team_id: number; app_id: string }

export class PushDeviceBindingRequirementsService {
    private postgres: PostgresRouter
    private cachedRequiredApps: LazyLoader<Set<string>>
    private primaryReads = new Map<number, Promise<Set<string>>>()

    constructor(
        postgres: PostgresRouter,
        private lookupTimeoutMs = LOOKUP_TIMEOUT_MS
    ) {
        this.postgres = postgres.withConnectionTimeout(lookupTimeoutMs)
        this.cachedRequiredApps = new LazyLoader({
            name: 'push_device_binding_requirements',
            refreshAgeMs: 60_000,
            refreshJitterMs: 10_000,
            loaderRetry: DEFAULT_LOADER_RETRY,
            loader: async (teamIds) => await this.fetchRequiredApps(teamIds.map(Number), PostgresUse.COMMON_READ),
        })
    }

    public async appsRequiringDeviceBinding(
        teamId: number,
        { fromPrimary }: { fromPrimary: boolean }
    ): Promise<ReadonlySet<string>> {
        if (!fromPrimary) {
            return (await this.cachedRequiredApps.get(String(teamId))) ?? new Set()
        }
        let read = this.primaryReads.get(teamId)
        if (!read) {
            read = this.fetchRequiredApps([teamId], PostgresUse.COMMON_WRITE)
                .then((requiredApps) => requiredApps[String(teamId)])
                .finally(() => this.primaryReads.delete(teamId))
            this.primaryReads.set(teamId, read)
        }
        return await read
    }

    private async fetchRequiredApps(teamIds: number[], use: PostgresUse): Promise<Record<string, Set<string>>> {
        const lookup = {
            text: `/* nodejs:fetchPushAppsRequiringDeviceBinding */ SELECT team_id, app_id FROM (
                 SELECT team_id,
                        CASE kind WHEN 'firebase' THEN config->>'project_id' ELSE config->>'bundle_id' END AS app_id
                 FROM posthog_integration
                 WHERE team_id = ANY($1)
                   AND kind IN ('firebase', 'apns')
                   AND config->>'push_identity_verification' = 'required'
             ) required_channels
             WHERE app_id IS NOT NULL`,
            values: [teamIds],
            query_timeout: this.lookupTimeoutMs,
        }
        const { rows } = await this.postgres.query<RequiredPushAppRow>(
            use,
            lookup,
            undefined,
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
