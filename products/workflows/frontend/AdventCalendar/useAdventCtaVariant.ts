import { useValues } from 'kea'
import posthog from 'posthog-js'
import { useEffect, useState } from 'react'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic, peekFeatureFlag, reportFeatureFlagExposure } from 'lib/logic/featureFlagLogic'
import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { hasThisPageLoadsValue } from '../MessagingCta/useMessagingCta'
import { AdventCtaVariant, adventCtaEnrolledVariant } from './adventCta'

const FLAG = FEATURE_FLAGS.WORKFLOWS_ADVENT_CALENDAR_CTA

export function useAdventCtaVariant(): AdventCtaVariant {
    const { featureFlags } = useValues(featureFlagLogic)
    const [flagAnswered, setFlagAnswered] = useState(() => hasThisPageLoadsValue(FLAG))
    useEffect(
        () => posthog.onFeatureFlags(() => setFlagAnswered((answered) => answered || hasThisPageLoadsValue(FLAG))),
        []
    )
    const enrolledVariant = adventCtaEnrolledVariant({
        flagValue: peekFeatureFlag(featureFlags, FLAG),
        flagAnswered,
        createsWorkflows: !getAccessControlDisabledReason(
            AccessControlResourceType.Workflow,
            AccessControlLevel.Editor
        ),
        sendsEmails: !!peekFeatureFlag(featureFlags, FEATURE_FLAGS.WORKFLOWS_TRANSACTIONAL_EMAIL_API),
    })

    useEffect(() => {
        if (enrolledVariant) {
            reportFeatureFlagExposure(featureFlags, FLAG)
        }
    }, [enrolledVariant, featureFlags])

    return enrolledVariant ?? 'control'
}
