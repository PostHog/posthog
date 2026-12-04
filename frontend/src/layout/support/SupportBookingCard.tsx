import clsx from 'clsx'
import { useValues } from 'kea'
import posthog from 'posthog-js'
import { type ReactElement, type ReactNode, useEffect, useId } from 'react'

import { LemonButton, Tooltip } from '@posthog/lemon-ui'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import daniel from './onboarding-team/daniel.png'
import jordan from './onboarding-team/jordan.png'
import magda from './onboarding-team/magda.png'
import mark from './onboarding-team/mark.png'

const team = [
    {
        name: 'Magda Olszewska',
        portrait: magda,
        background: 'bg-emerald-400',
        bio: 'Magda has a background in customer experience and user safety. Based in southern Spain, she loves modern art and finding new coffee spots.',
    },
    {
        name: 'Daniel Danilov',
        portrait: daniel,
        background: 'bg-cyan-500',
        bio: 'Daniel has worked across support, web development, and product analytics. Outside work, he writes and plays games like Dota 2.',
    },
    {
        name: 'Mark Goings',
        portrait: mark,
        background: 'bg-violet-400',
        bio: 'Mark helps customers adapt their software to the way they work. In his spare time he tinkers with gadgets, plays video games, and bakes.',
    },
    {
        name: 'Jordan Terry',
        portrait: jordan,
        background: 'bg-[var(--color-blue-400)]',
        bio: 'Jordan brings a background in software engineering and customer support. He lives in Utah and enjoys snowboarding, fishing, and coaching baseball.',
    },
]

export const SUPPORT_BOOKING_TITLE = 'Talk to the PostHog team'

type BookingPlacement = 'support_panel' | 'popup'

export function LemonSupportBookingCard({
    className,
    placement = 'support_panel',
}: {
    className?: string
    placement?: BookingPlacement
}): JSX.Element {
    return (
        <SupportBookingCard
            className={className}
            placement={placement}
            renderProfile={(trigger, content) => (
                <Tooltip title={content} openOnClick interactive>
                    {trigger}
                </Tooltip>
            )}
            renderAction={(href, onClick) => (
                <LemonButton
                    type={placement === 'popup' ? 'primary' : 'secondary'}
                    fullWidth
                    center
                    to={href}
                    targetBlank
                    aria-label="Book a call (opens in a new tab)"
                    data-attr="onboarding-booking-link"
                    onClick={onClick}
                >
                    Book a call
                </LemonButton>
            )}
        />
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
    renderAction: (href: string, onClick: () => void) => ReactNode
    renderProfile: (trigger: ReactElement, content: ReactNode) => ReactNode
}): JSX.Element | null {
    const { featureFlags } = useValues(featureFlagLogic)
    const isPopup = placement === 'popup'
    const visible = isPopup || featureFlags[FEATURE_FLAGS.ONBOARDING_BOOKING_CALL_SUPPORT_SIDEBAR_ENABLED] === 'test'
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
                'flex flex-col gap-3',
                !isPopup && 'rounded-lg border border-primary bg-surface-secondary p-3',
                className
            )}
        >
            <ul className="isolate m-0 flex list-none -space-x-2 p-0">
                {team.map(({ name, portrait, background, bio }, index) => (
                    <li key={name} className="group/portrait relative z-0 size-9 shrink-0 hover:z-10 focus-within:z-10">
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
            <div>
                {!isPopup && <h3 className="m-0 text-sm font-semibold">{SUPPORT_BOOKING_TITLE}</h3>}
                <p className={clsx('m-0 text-secondary', isPopup ? 'text-sm' : 'mt-1 text-xs')}>
                    Get advice on what to track and how to get more out of the data you already collect.
                </p>
            </div>
            {renderAction('https://calendly.com/posthog-onboarding-team', () =>
                posthog.capture('onboarding-book-call-clicked', { placement })
            )}
        </section>
    )
}
