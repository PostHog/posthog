import { useValues } from 'kea'
import { useEffect, useRef, useState } from 'react'

import { preflightLogic } from 'lib/logic/preflightLogic'
import { sceneLogic } from 'scenes/sceneLogic'
import { Scene } from 'scenes/sceneTypes'
import { userLogic } from 'scenes/userLogic'

import { supportBookingPopupClaimCreate } from 'products/growth/frontend/generated/api'

import { SupportBookingCallout } from './SupportBookingCallout'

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

function OrganizationBookingPopup({ organizationId }: { organizationId: string }): JSX.Element | null {
    const reservationId = useRef<string | null>(null)
    const claim = useRef<ReturnType<typeof supportBookingPopupClaimCreate> | null>(null)
    const [open, setOpen] = useState(false)

    useEffect(() => {
        let mounted = true
        reservationId.current ??= crypto.randomUUID()
        let timer: number | undefined
        const token = reservationId.current
        const reserve = (): void => {
            claim.current ??= supportBookingPopupClaimCreate(organizationId, { reservation_id: token })
            void claim.current.then(
                ({ claimed, retry_after }) => {
                    if (mounted && claimed) {
                        setOpen(true)
                    } else if (mounted && retry_after > 0) {
                        claim.current = null
                        timer = window.setTimeout(reserve, (retry_after + 1) * 1000)
                    }
                },
                () => {
                    if (mounted) {
                        claim.current = null
                        timer = window.setTimeout(reserve, 5000)
                    }
                }
            )
        }
        reserve()
        return () => {
            mounted = false
            window.clearTimeout(timer)
        }
    }, [organizationId])

    useEffect(() => {
        if (open && reservationId.current) {
            const token = reservationId.current
            let attempts = 0
            const confirmShown = (): void => {
                attempts++
                void supportBookingPopupClaimCreate(
                    organizationId,
                    { reservation_id: token, shown: true },
                    { keepalive: true }
                ).catch(() => {
                    if (attempts < 12) {
                        window.setTimeout(confirmShown, 5000)
                    }
                })
            }
            confirmShown()
        }
    }, [open, organizationId])

    return open ? <SupportBookingCallout onClose={() => setOpen(false)} /> : null
}
