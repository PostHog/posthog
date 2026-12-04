import { useValues } from 'kea'
import { useEffect, useRef, useState } from 'react'

import { LemonModal } from '@posthog/lemon-ui'

import { preflightLogic } from 'lib/logic/preflightLogic'
import { sceneLogic } from 'scenes/sceneLogic'
import { Scene } from 'scenes/sceneTypes'
import { userLogic } from 'scenes/userLogic'

import { supportBookingPopupClaimCreate } from 'products/growth/frontend/generated/api'

import { LemonSupportBookingCard, SUPPORT_BOOKING_TITLE } from './SupportBookingCard'

export function SupportBookingPopup(): JSX.Element | null {
    const { user } = useValues(userLogic)
    const { isCloudOrDev } = useValues(preflightLogic)
    const { activeSceneId } = useValues(sceneLogic)
    const organizationId = user?.organization?.id

    if (
        !organizationId ||
        !isCloudOrDev ||
        user.is_impersonated ||
        user.team?.is_demo ||
        !activeSceneId ||
        activeSceneId === Scene.Onboarding ||
        activeSceneId === Scene.OnboardingWelcome ||
        activeSceneId === Scene.OnboardingCoupon
    ) {
        return null
    }

    return <OrganizationBookingPopup key={organizationId} organizationId={organizationId} />
}

function OrganizationBookingPopup({ organizationId }: { organizationId: string }): JSX.Element {
    const claim = useRef<ReturnType<typeof supportBookingPopupClaimCreate> | null>(null)
    const [open, setOpen] = useState(false)

    useEffect(() => {
        let mounted = true
        claim.current ??= supportBookingPopupClaimCreate(organizationId)
        void claim.current.then(
            ({ claimed }) => {
                if (mounted && claimed) {
                    setOpen(true)
                }
            },
            () => {}
        )
        return () => {
            mounted = false
        }
    }, [organizationId])

    return (
        <LemonModal
            isOpen={open}
            onClose={() => setOpen(false)}
            title={SUPPORT_BOOKING_TITLE}
            width={400}
            data-attr="onboarding-booking-popup"
        >
            {open && <LemonSupportBookingCard placement="popup" />}
        </LemonModal>
    )
}
