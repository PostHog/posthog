import { useValues } from 'kea'

import { FEATURE_FLAGS } from 'lib/constants'
import {
    type FeatureFlagsSet,
    featureFlagLogic,
    peekFeatureFlag,
    reportFeatureFlagExposure,
} from 'lib/logic/featureFlagLogic'

import { isSelfDrivingQuillUi } from '../inbox/utils/selfDrivingQuillUi'

export const SPACES_LABEL = 'Spaces'

// Peeks flags so logics mounted outside the spaces surface do not fire premature exposure events.
export function isSelfDrivingSpacesEnabled(featureFlags: FeatureFlagsSet): boolean {
    return (
        isSelfDrivingQuillUi(featureFlags) && Boolean(peekFeatureFlag(featureFlags, FEATURE_FLAGS.SELF_DRIVING_SPACES))
    )
}

export function selectSelfDrivingSpacesEnabled(featureFlags: FeatureFlagsSet): boolean {
    return isSelfDrivingSpacesEnabled(featureFlags)
}

export function useSelfDrivingSpacesEnabled(): boolean {
    const { featureFlags, receivedFeatureFlags } = useValues(featureFlagLogic)
    return receivedFeatureFlags && isSelfDrivingSpacesEnabled(featureFlags)
}

export function reportSelfDrivingSpacesExposure(featureFlags: FeatureFlagsSet): void {
    if (isSelfDrivingQuillUi(featureFlags)) {
        reportFeatureFlagExposure(featureFlags, FEATURE_FLAGS.SELF_DRIVING_SPACES)
    }
}
