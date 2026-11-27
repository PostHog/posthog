import type { FeatureFlagGroupType, FeatureFlagType } from '~/types'

import { isV1FeatureFlagConfig } from '../featureFlagConfigFormat'

function replicatedDefinition(flag: Partial<FeatureFlagType>): unknown {
    const filters = flag.filters && isV1FeatureFlagConfig(flag.filters) ? flag.filters : null
    return {
        key: flag.key,
        name: flag.name ?? '',
        bucketing_identifier: flag.bucketing_identifier ?? null,
        // Rollout stays per project, and the sort key exists only in the form.
        groups: (filters?.groups ?? []).map(
            ({ rollout_percentage, sort_key, ...group }: FeatureFlagGroupType) => group
        ),
        multivariate: filters?.multivariate ?? null,
        payloads: filters?.payloads ?? {},
        // The same keys as REPLICATED_FILTER_KEYS in products/feature_flags/backend/replication/conditions.py.
        aggregation_group_type_index: filters?.aggregation_group_type_index ?? null,
        early_exit: !!filters?.early_exit,
    }
}

/** Whether a save of a replica changes what its source replicates, so it would stop the replication.
 * On/off and rollout percentages stay per project and keep it attached. */
export function replicatedFieldsChanged(
    original: Partial<FeatureFlagType> | null,
    updated: Partial<FeatureFlagType> | null
): boolean {
    if (!original || !updated?.replica_of) {
        return false
    }
    return JSON.stringify(replicatedDefinition(original)) !== JSON.stringify(replicatedDefinition(updated))
}
