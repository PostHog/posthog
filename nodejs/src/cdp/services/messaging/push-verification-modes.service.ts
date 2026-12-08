import { PostgresRouter, PostgresUse } from '~/common/utils/db/postgres'
import { LazyLoader } from '~/common/utils/lazy-loader'

import { strictestVerificationMode } from '../../utils/push-subscription-utils'

type PushChannelRow = { team_id: number; kind: string; config: Record<string, any> | null }

// A step names its own channels, but another channel of the same app id can require verification the step's does not.
export class PushVerificationModesService {
    private lazyLoader: LazyLoader<Record<string, string>>

    constructor(private postgres: Pick<PostgresRouter, 'query'>) {
        this.lazyLoader = new LazyLoader({
            name: 'push_verification_modes',
            refreshAgeMs: 60_000,
            refreshJitterMs: 10_000,
            loader: async (teamIds) => await this.fetchModes(teamIds),
        })
    }

    public async strictestFor(teamId: number, appIdentifier: string): Promise<string> {
        const modes = await this.lazyLoader.get(String(teamId))
        return modes?.[appIdentifier] ?? 'disabled'
    }

    private async fetchModes(teamIds: string[]): Promise<Record<string, Record<string, string>>> {
        const { rows } = await this.postgres.query<PushChannelRow>(
            PostgresUse.COMMON_READ,
            `SELECT team_id, kind, config FROM posthog_integration
             WHERE team_id = ANY($1) AND kind IN ('firebase', 'apns')`,
            [teamIds.map(Number)],
            'fetchPushVerificationModes'
        )
        const modes: Record<string, Record<string, string>> = Object.fromEntries(teamIds.map((id) => [id, {}]))
        for (const row of rows) {
            const appIdentifier = row.kind === 'firebase' ? row.config?.project_id : row.config?.bundle_id
            const teamModes = modes[String(row.team_id)]
            if (typeof appIdentifier !== 'string' || !teamModes) {
                continue
            }
            teamModes[appIdentifier] = strictestVerificationMode([
                teamModes[appIdentifier],
                row.config?.push_identity_verification,
            ])
        }
        return modes
    }
}
