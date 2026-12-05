import { getContext, useValues } from 'kea'

import { FEATURE_FLAGS } from 'lib/constants'
import {
    type FeatureFlagsSet,
    featureFlagLogic,
    peekFeatureFlag,
    reportFeatureFlagExposure,
} from 'lib/logic/featureFlagLogic'
import { teamLogic } from 'scenes/teamLogic'

import { isSelfDrivingQuillUi } from '../inbox/utils/selfDrivingQuillUi'
import { isSpaceId } from './spaceTypes'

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

export function isSpacesGateAndTeamActive(
    requestContext?: ReturnType<typeof getContext>,
    expectedTeamId?: number | null
): boolean {
    if (requestContext !== undefined && getContext() !== requestContext) {
        return false
    }
    const flags = featureFlagLogic.findMounted()?.values
    if (!flags?.receivedFeatureFlags || !isSelfDrivingSpacesEnabled(flags.featureFlags)) {
        return false
    }
    const currentTeamId = teamLogic.findMounted()?.values.currentTeamId ?? null
    if (currentTeamId === null) {
        return false
    }
    if (expectedTeamId !== undefined && currentTeamId !== expectedTeamId) {
        return false
    }
    return true
}

export function canLoadSpaceResource(spacesEnabled: boolean, currentTeamId: number | null, spaceId: string): boolean {
    return spacesEnabled && Boolean(currentTeamId) && isSpaceId(spaceId)
}

export function createSpacesReloadListeners(syncInitialLoads: () => void): Record<string, () => void> {
    return {
        [teamLogic.actionTypes.loadCurrentTeamSuccess]: syncInitialLoads,
        [featureFlagLogic.actionTypes.setFeatureFlags]: syncInitialLoads,
    }
}
