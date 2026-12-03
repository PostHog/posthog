import { PostgresRouter, PostgresUse } from '~/common/utils/db/postgres'
import { DEFAULT_LOADER_RETRY, LazyLoader } from '~/common/utils/lazy-loader'
import { internalFetch } from '~/common/utils/request'

export type ABTestAssignment = { flagKey: string; variant: string | null }

type ExperimentFlag = { flagKey: string; apiToken: string; active: boolean }

/** Asks the flags service which variant of an experiment's flag a person gets. */
export class ABTestAssignmentService {
    private experimentFlags: LazyLoader<ExperimentFlag>

    constructor(
        private postgres: PostgresRouter,
        private flagsServiceUrl: string
    ) {
        this.experimentFlags = new LazyLoader({
            name: 'hogflow_ab_test_experiment_flags',
            loader: async (keys) => await this.fetchExperimentFlags(keys),
            loaderRetry: DEFAULT_LOADER_RETRY,
            // A just-published experiment may not be on the read replica yet, and the step retries in 10s.
            refreshNullAgeMs: 5000,
            refreshJitterMs: 1000,
        })
    }

    async assign(teamId: number, experimentId: number, distinctId: string): Promise<ABTestAssignment> {
        const flag = await this.experimentFlags.get(`${teamId}:${experimentId}`)
        if (!flag) {
            throw new Error(`Experiment ${experimentId} has no feature flag in this project`)
        }
        // Always ask, because the cached row can say inactive for minutes after a test resumes.
        const response = await internalFetch(`${this.flagsServiceUrl}/flags?v=2`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ token: flag.apiToken, distinct_id: distinctId, flag_keys: [flag.flagKey] }),
        })
        if (response.status !== 200) {
            await response.dump()
            throw new Error(`Flags service answered ${response.status}`)
        }
        const body = (await response.json()) as {
            errorsWhileComputingFlags?: boolean
            flags?: Record<string, { variant?: string | null; failed?: boolean }>
        }
        // A failed evaluation still answers 200, and taking control then would skip the step's retries.
        // The errors flag covers the whole project, so it only counts when our flag is missing.
        const evaluated = body.flags?.[flag.flagKey]
        if (evaluated ? evaluated.failed : body.errorsWhileComputingFlags) {
            throw new Error(`Flags service could not evaluate ${flag.flagKey}`)
        }
        if (!evaluated) {
            // A paused experiment's flag is inactive and left out, so nobody is in the test.
            if (!flag.active) {
                return { flagKey: flag.flagKey, variant: null }
            }
            // An active flag can be missing after a stale cache, a quota limit or an IP block, so retry rather than take control.
            throw new Error(`Flags service left out ${flag.flagKey}`)
        }
        return { flagKey: flag.flagKey, variant: evaluated.variant ?? null }
    }

    private async fetchExperimentFlags(keys: string[]): Promise<Record<string, ExperimentFlag | null>> {
        const experimentIds = keys.map((key) => Number(key.split(':')[1]))
        const { rows } = await this.postgres.query<{
            id: number
            team_id: number
            key: string
            api_token: string
            active: boolean
        }>(
            PostgresUse.COMMON_READ,
            `SELECT e.id, e.team_id, f.key, f.active, t.api_token
             FROM posthog_experiment e
             JOIN posthog_featureflag f ON f.id = e.feature_flag_id
             JOIN posthog_team t ON t.id = e.team_id
             WHERE e.id = ANY($1) AND e.deleted = false`,
            [experimentIds],
            'fetchABTestExperimentFlags'
        )
        const result: Record<string, ExperimentFlag | null> = Object.fromEntries(keys.map((key) => [key, null]))
        for (const row of rows) {
            const key = `${row.team_id}:${row.id}`
            if (key in result) {
                result[key] = { flagKey: row.key, apiToken: row.api_token, active: row.active }
            }
        }
        return result
    }
}
