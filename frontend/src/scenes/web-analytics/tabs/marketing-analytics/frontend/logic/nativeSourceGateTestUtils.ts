import { FeatureFlagKey } from 'lib/constants'

import { NativeMarketingSource } from '~/queries/schema/schema-general'

import { NATIVE_SOURCE_FEATURE_FLAGS } from './utils'

export const TEST_SOURCE_ROLLOUT_FLAG = 'test-source-rollout' as FeatureFlagKey

// Gate tests must not depend on which sources are rolling out, so they swap in a fake gate and restore the map.
export function gateNativeSourceForTest(source: NativeMarketingSource): () => void {
    const original = { ...NATIVE_SOURCE_FEATURE_FLAGS }
    const replaceGates = (gates: typeof NATIVE_SOURCE_FEATURE_FLAGS): void => {
        for (const key of Object.keys(NATIVE_SOURCE_FEATURE_FLAGS) as NativeMarketingSource[]) {
            delete NATIVE_SOURCE_FEATURE_FLAGS[key]
        }
        Object.assign(NATIVE_SOURCE_FEATURE_FLAGS, gates)
    }
    replaceGates({ [source]: TEST_SOURCE_ROLLOUT_FLAG })
    return () => replaceGates(original)
}
