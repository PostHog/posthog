import type { FeatureFlagGroupType, FeatureFlagType } from '~/types'

import { isV1FeatureFlagConfig } from '../featureFlagConfigFormat'

/** The form keys each release condition by its sort key, so a replicating flag uses its condition ID as that key.
 * The ID then follows the condition through reorders and edits until the save sends it back. */
export function withConditionIdsAsSortKeys<T extends Partial<FeatureFlagType>>(flag: T): T {
    const conditionIds = flag.condition_ids
    if (!conditionIds || !flag.filters || !isV1FeatureFlagConfig(flag.filters)) {
        return flag
    }
    const groups = (flag.filters.groups ?? []).map((group: FeatureFlagGroupType, index: number) => ({
        ...group,
        sort_key: conditionIds[index] ?? group.sort_key,
    }))
    return { ...flag, filters: { ...flag.filters, groups } }
}

/** The condition IDs a save sends: the stored ID for each condition that has one, and null for a new condition.
 * Undefined for a flag that doesn't replicate. */
export function conditionIdsForSave(flag: Partial<FeatureFlagType>): (string | null)[] | undefined {
    const conditionIds = flag.condition_ids
    if (!conditionIds || !flag.filters || !isV1FeatureFlagConfig(flag.filters)) {
        return undefined
    }
    const stored = new Set(conditionIds)
    return (flag.filters.groups ?? []).map((group: FeatureFlagGroupType) =>
        group.sort_key && stored.has(group.sort_key) ? group.sort_key : null
    )
}
