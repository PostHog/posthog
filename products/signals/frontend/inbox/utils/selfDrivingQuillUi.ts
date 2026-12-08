import { useValues } from 'kea'

import { FEATURE_FLAGS } from 'lib/constants'
import {
    type FeatureFlagsSet,
    featureFlagLogic,
    peekFeatureFlag,
    reportFeatureFlagExposure,
} from 'lib/logic/featureFlagLogic'

// Reading a flag through `featureFlags` records an exposure on first read, wherever it happens. The inbox logics and
// cards also mount outside the inbox scene, so they peek, and only the scene itself reports the exposure.
export function isSelfDrivingQuillUi(featureFlags: FeatureFlagsSet): boolean {
    return (
        !!peekFeatureFlag(featureFlags, FEATURE_FLAGS.TODAY_RAIL_NAV) &&
        peekFeatureFlag(featureFlags, FEATURE_FLAGS.SELF_DRIVING_QUILL_UI) === 'test'
    )
}

export function useSelfDrivingQuillUi(): boolean {
    const { featureFlags } = useValues(featureFlagLogic)
    return isSelfDrivingQuillUi(featureFlags)
}

/** The experiment only enrolls people on the new navigation, because the Quill inbox needs its shell. */
export function reportSelfDrivingQuillUiExposure(featureFlags: FeatureFlagsSet): void {
    if (peekFeatureFlag(featureFlags, FEATURE_FLAGS.TODAY_RAIL_NAV)) {
        reportFeatureFlagExposure(featureFlags, FEATURE_FLAGS.SELF_DRIVING_QUILL_UI)
    }
}
