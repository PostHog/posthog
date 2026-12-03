import type { FeatureFlagType } from '~/types'

import { replicatedFieldsChanged } from './replicaEdits'

const REPLICA_OF = { flag_id: 1, flag_key: 'checkout', project_id: 2, project_name: 'Staging' }
const flag = (groups: Record<string, any>[], extra: Partial<FeatureFlagType> = {}): Partial<FeatureFlagType> =>
    ({ key: 'checkout', name: '', replica_of: REPLICA_OF, filters: { groups }, ...extra }) as Partial<FeatureFlagType>

describe('replicatedFieldsChanged', () => {
    const email = { properties: [{ key: 'email', type: 'person', value: 'a', operator: 'exact' }] }

    it.each([
        ['a rollout change', flag([{ ...email, rollout_percentage: 80 }]), false],
        ['an on/off change', flag([{ ...email, rollout_percentage: 10 }], { active: false }), false],
        ['a property change', flag([{ ...email, properties: [], rollout_percentage: 10 }]), true],
        ['a name change', flag([{ ...email, rollout_percentage: 10 }], { name: 'new' }), true],
        [
            'turning on early exit',
            {
                ...flag([{ ...email, rollout_percentage: 10 }]),
                filters: { groups: [{ ...email }], early_exit: true },
            } as Partial<FeatureFlagType>,
            true,
        ],
    ])('%s', (_name, updated, expected) => {
        expect(replicatedFieldsChanged(flag([{ ...email, rollout_percentage: 10, sort_key: 'a' }]), updated)).toBe(
            expected
        )
    })
})
