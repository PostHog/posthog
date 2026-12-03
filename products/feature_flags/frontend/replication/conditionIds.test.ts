import type { FeatureFlagType } from '~/types'

import { conditionIdsForSave, withConditionIdsAsSortKeys } from './conditionIds'

const flag = (groups: Record<string, any>[], condition_ids?: string[] | null): Partial<FeatureFlagType> =>
    ({ condition_ids, filters: { groups } }) as Partial<FeatureFlagType>

describe('replication condition IDs', () => {
    it('sends the stored ID of each condition after a reorder, and null for a new one', () => {
        const loaded = withConditionIdsAsSortKeys(
            flag([{ rollout_percentage: 10 }, { rollout_percentage: 20 }], ['a', 'b'])
        )
        const [first, second] = loaded.filters!.groups!
        const edited = { ...loaded, filters: { groups: [second, { sort_key: 'new-key' }, first] } }

        expect(conditionIdsForSave(edited)).toEqual(['b', null, 'a'])
    })

    it('sends nothing for a flag that does not replicate', () => {
        expect(conditionIdsForSave(flag([{ sort_key: 'x' }], null))).toBeUndefined()
    })
})
