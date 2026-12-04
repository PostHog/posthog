import { LemonModal } from '@posthog/lemon-ui'

import { LemonSupportBookingCard, SUPPORT_BOOKING_TITLE } from './SupportBookingCard'

export function SupportBookingDialog({ open, onClose }: { open: boolean; onClose: () => void }): JSX.Element {
    return (
        <LemonModal
            isOpen={open}
            onClose={onClose}
            title={SUPPORT_BOOKING_TITLE}
            width={400}
            data-attr="onboarding-booking-popup"
        >
            {open && <LemonSupportBookingCard placement="popup" />}
        </LemonModal>
    )
}
