import { useValues } from 'kea'
import { useEffect, useState } from 'react'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { preflightLogic } from 'lib/logic/preflightLogic'
import { sceneLogic } from 'scenes/sceneLogic'
import { Scene } from 'scenes/sceneTypes'
import { userLogic } from 'scenes/userLogic'

import { SupportBookingCallout } from './SupportBookingCallout'

export function SupportBookingPopup(): JSX.Element | null {
    const { user } = useValues(userLogic)
    const { isCloudOrDev } = useValues(preflightLogic)
    const { activeSceneId } = useValues(sceneLogic)
    const { featureFlags, receivedFeatureFlags } = useValues(featureFlagLogic)
    const organizationId = user?.organization?.id

    if (
        !organizationId ||
        !isCloudOrDev ||
        user.is_impersonated ||
        user.team?.is_demo ||
        !receivedFeatureFlags ||
        featureFlags[FEATURE_FLAGS.ONBOARDING_BOOKING_CALL_POPUP_ENABLED] !== true ||
        !activeSceneId ||
        activeSceneId === Scene.Onboarding ||
        activeSceneId === Scene.OnboardingWelcome ||
        activeSceneId === Scene.OnboardingCoupon
    ) {
        return null
    }

    return <OrganizationBookingPopup key={organizationId} organizationId={organizationId} />
}

function OrganizationBookingPopup({ organizationId }: { organizationId: string }): JSX.Element | null {
    const [open, setOpen] = useState(false)

    useEffect(() => {
        const key = `support-booking-popup-shown:${organizationId}`
        try {
            if (!window.localStorage.getItem(key)) {
                window.localStorage.setItem(key, 'true')
                setOpen(true)
            }
        } catch {
            setOpen(true)
        }
    }, [organizationId])

    return open ? <SupportBookingCallout onClose={() => setOpen(false)} /> : null
}
