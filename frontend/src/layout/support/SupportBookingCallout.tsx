import { useValues } from 'kea'
import { useId } from 'react'

import { IconExternal, IconX } from '@posthog/icons'
import { Button, Card, Heading, Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@posthog/quill'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic, getFeatureFlagPayload } from 'lib/logic/featureFlagLogic'

import { getBookingTitle, SupportBookingCard } from './SupportBookingCard'

export function SupportBookingCallout({ onClose }: { onClose: () => void }): JSX.Element {
    const titleId = useId()
    useValues(featureFlagLogic)
    const title = getBookingTitle(getFeatureFlagPayload(FEATURE_FLAGS.ONBOARDING_BOOKING_CALL_POPUP_ENABLED))

    return (
        <Card
            size="sm"
            role="complementary"
            aria-labelledby={titleId}
            className="fixed right-4 bottom-16 z-[var(--z-drawer)] w-80 max-w-[calc(100%_-_2rem)] gap-2 px-3 shadow-md"
            data-attr="onboarding-booking-popup"
        >
            <div className="flex items-center justify-between gap-2">
                <Heading size="sm" id={titleId} render={<h2 className="m-0" />}>
                    {title}
                </Heading>
                <Button
                    size="icon-xs"
                    aria-label="Dismiss booking popup"
                    tooltip="Dismiss booking popup"
                    onClick={onClose}
                >
                    <IconX />
                </Button>
            </div>
            <TooltipProvider>
                <SupportBookingCard
                    placement="popup"
                    renderProfile={(trigger, content) => (
                        <Tooltip>
                            <TooltipTrigger render={trigger} closeOnClick={false} />
                            <TooltipContent>{content}</TooltipContent>
                        </Tooltip>
                    )}
                    renderAction={(href, onClick, label) => (
                        <Button
                            variant="outline"
                            size="sm"
                            className="self-start"
                            // eslint-disable-next-line react/forbid-elements -- Quill supplies the button styling, and an anchor preserves native link behavior.
                            render={<a href={href} target="_blank" rel="noopener noreferrer" />}
                            aria-label={`${label} (opens in a new tab)`}
                            data-attr="onboarding-booking-link"
                            onClick={onClick}
                        >
                            {label}
                            <IconExternal />
                        </Button>
                    )}
                />
            </TooltipProvider>
        </Card>
    )
}
