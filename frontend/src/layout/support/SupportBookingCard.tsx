import clsx from 'clsx'
import { useValues } from 'kea'
import posthog from 'posthog-js'
import { type ReactElement, type ReactNode, useEffect, useId } from 'react'

import { IconExternal } from '@posthog/icons'
import { Button, Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@posthog/quill'
import { Text } from '@posthog/quill'

import { FEATURE_FLAGS } from 'lib/constants'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { featureFlagLogic, getFeatureFlagPayload } from 'lib/logic/featureFlagLogic'

const team = [
    {
        name: 'Magda Olszewska',
        portrait:
            'https://res.cloudinary.com/dmukukwp6/image/upload/w_96,q_auto,f_auto/v1742047527/Magda_1690bcdc10.png',
        background: 'bg-emerald-400',
        bio: 'Magda has a background in customer experience and user safety. Based in southern Spain, she loves modern art and finding new coffee spots.',
    },
    {
        name: 'Daniel Danilov',
        portrait:
            'https://res.cloudinary.com/dmukukwp6/image/upload/w_96,q_auto,f_auto/v1756150325/daniel_d_32ac2b94a9.png',
        background: 'bg-cyan-500',
        bio: 'Daniel has worked across support, web development, and product analytics. Outside work, he writes and plays games like Dota 2.',
    },
    {
        name: 'Mark Goings',
        portrait:
            'https://res.cloudinary.com/dmukukwp6/image/upload/w_96,q_auto,f_auto/v1782151841/people_mark_g_1_60833cbf95.png',
        background: 'bg-violet-400',
        bio: 'Mark helps customers adapt their software to the way they work. In his spare time he tinkers with gadgets, plays video games, and bakes.',
    },
    {
        name: 'Jordan Terry',
        portrait:
            'https://res.cloudinary.com/dmukukwp6/image/upload/w_96,q_auto,f_auto/v1791320109/jordan_t_1_cab384660c.png',
        background: 'bg-[var(--color-blue-400)]',
        bio: 'Jordan brings a background in software engineering and customer support. He lives in Utah and enjoys snowboarding, fishing, and coaching baseball.',
    },
]

export const SUPPORT_BOOKING_TITLE = 'Talk to the PostHog team'
const bookingDescription = 'Get advice on what to track and how to get more out of the data you already collect.'
const defaultBookingUrl = 'https://calendly.com/posthog-onboarding-team'

type BookingPlacement = 'support_panel' | 'popup'

export function getBookingTitle(payload: unknown): string {
    return typeof payload === 'object' && payload !== null && 'title' in payload && typeof payload.title === 'string'
        ? payload.title.trim() || SUPPORT_BOOKING_TITLE
        : SUPPORT_BOOKING_TITLE
}

export function QuillSupportBookingCard({ className }: { className?: string }): JSX.Element {
    return (
        <TooltipProvider>
            <SupportBookingCard
                className={className}
                renderProfile={(trigger, content) => (
                    <Tooltip>
                        <TooltipTrigger render={trigger} closeOnClick={false} />
                        <TooltipContent>{content}</TooltipContent>
                    </Tooltip>
                )}
                renderAction={(href, onClick, label) => (
                    <Button
                        variant="outline"
                        nativeButton={false}
                        render={<LinkPrimitive to={href} target="_blank" />}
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
    )
}

export function SupportBookingCard({
    className,
    placement = 'support_panel',
    renderAction,
    renderProfile,
}: {
    className?: string
    placement?: BookingPlacement
    renderAction: (href: string, onClick: () => void, label: string) => ReactNode
    renderProfile: (trigger: ReactElement, content: ReactNode) => ReactNode
}): JSX.Element | null {
    const { featureFlags } = useValues(featureFlagLogic)
    const isPopup = placement === 'popup'
    const visible = isPopup || featureFlags[FEATURE_FLAGS.ONBOARDING_BOOKING_CALL_SUPPORT_SIDEBAR_ENABLED] === 'test'
    const payload: unknown = getFeatureFlagPayload(
        isPopup
            ? FEATURE_FLAGS.ONBOARDING_BOOKING_CALL_POPUP_ENABLED
            : FEATURE_FLAGS.ONBOARDING_BOOKING_CALL_SUPPORT_SIDEBAR_ENABLED
    )
    const url = typeof payload === 'object' && payload !== null && 'url' in payload ? payload.url : undefined
    const buttonLabel =
        typeof payload === 'object' &&
        payload !== null &&
        'button_label' in payload &&
        typeof payload.button_label === 'string'
            ? payload.button_label.trim() || 'Book a call'
            : 'Book a call'
    const subtitle =
        typeof payload === 'object' && payload !== null && 'subtitle' in payload && typeof payload.subtitle === 'string'
            ? payload.subtitle.trim() || bookingDescription
            : bookingDescription
    let bookingUrl = defaultBookingUrl
    if (typeof url === 'string') {
        try {
            if (new URL(url).protocol === 'https:') {
                bookingUrl = url
            }
        } catch {
            bookingUrl = defaultBookingUrl
        }
    }
    const profileBioId = useId()

    useEffect(() => {
        if (visible) {
            posthog.capture('onboarding booking link shown', { placement })
        }
    }, [placement, visible])

    if (!visible) {
        return null
    }

    return (
        <section
            className={clsx(
                'flex flex-col',
                isPopup ? 'gap-2' : 'gap-3 rounded-lg border border-primary bg-surface-secondary p-3',
                className
            )}
        >
            <ul className="isolate m-0 flex list-none -space-x-2 p-0">
                {team.map(({ name, portrait, background, bio }, index) => (
                    <li
                        key={name}
                        className={clsx(
                            'group/portrait relative z-0 shrink-0 hover:z-10 focus-within:z-10',
                            isPopup ? 'size-8' : 'size-9'
                        )}
                    >
                        {renderProfile(
                            <button
                                type="button"
                                aria-label={name}
                                aria-describedby={`${profileBioId}-${index}`}
                                className="block size-full cursor-help rounded-full p-0 focus-visible:outline-2 focus-visible:outline-offset-1"
                            >
                                <span
                                    className={`block size-full overflow-hidden rounded-full border-2 border-white motion-safe:transition-transform motion-safe:duration-200 motion-safe:ease-out motion-safe:group-hover/portrait:-translate-y-1 ${background}`}
                                >
                                    <img alt="" src={portrait} width={32} height={32} className="block size-full" />
                                </span>
                            </button>,
                            <span role="tooltip" className="block max-w-56 whitespace-normal text-start">
                                <strong className="mb-0.5 block">{name}</strong>
                                {bio}
                            </span>
                        )}
                        <span id={`${profileBioId}-${index}`} hidden>
                            {bio}
                        </span>
                    </li>
                ))}
            </ul>
            {isPopup ? (
                <Text size="xs" variant="muted">
                    {subtitle}
                </Text>
            ) : (
                <div>
                    <h3 className="m-0 text-sm font-semibold">{getBookingTitle(payload)}</h3>
                    <p className="m-0 mt-1 text-xs text-secondary">{subtitle}</p>
                </div>
            )}
            {renderAction(
                bookingUrl,
                () =>
                    posthog.capture('onboarding-book-call-clicked', {
                        location: isPopup ? 'popup' : 'support_sidebar',
                    }),
                buttonLabel
            )}
        </section>
    )
}
