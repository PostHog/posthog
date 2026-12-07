import { useActions, useValues } from 'kea'

import { IconArrowRight, IconCalendar, IconChevronRight } from '@posthog/icons'
import { LemonButton, LemonSkeleton, LemonTag } from '@posthog/lemon-ui'

import { messagingDrawerLogic } from '../drawer/messagingDrawerLogic'
import { MessagingKindIcon } from '../MessagingKindIcon'
import { overviewCardsLogic } from './overviewCardsLogic'

const SHOWN = 4

export function UpcomingCard({ onOpenCalendar }: { onOpenCalendar: () => void }): JSX.Element {
    const { upcoming, upcomingLoading } = useValues(overviewCardsLogic)
    const { loadUpcoming } = useActions(overviewCardsLogic)
    const { openPeek } = useActions(messagingDrawerLogic)
    const sends = upcoming?.sends ?? []
    const countLabel = upcoming?.capped ? `${sends.length}+` : `${sends.length}`

    return (
        <section
            className="flex min-w-0 flex-col gap-2 rounded-lg border bg-surface-primary p-4"
            data-attr="messaging-hub-upcoming"
        >
            <div className="flex items-center gap-2">
                <IconCalendar className="text-secondary" />
                <h3 className="m-0 text-sm font-semibold">Upcoming</h3>
                {sends.length > 0 && (
                    <span className="text-xs text-tertiary">{`${countLabel} in the next 30 days`}</span>
                )}
                <LemonButton
                    size="xsmall"
                    type="tertiary"
                    sideIcon={<IconArrowRight />}
                    onClick={onOpenCalendar}
                    className="ml-auto"
                    data-attr="messaging-hub-open-calendar"
                >
                    Calendar
                </LemonButton>
            </div>
            {upcoming === null && upcomingLoading ? (
                <div className="flex flex-col gap-2">
                    <LemonSkeleton className="h-9 w-full" />
                    <LemonSkeleton className="h-9 w-full" />
                </div>
            ) : upcoming === null ? (
                <div className="flex flex-col items-start gap-2 text-xs text-secondary">
                    Couldn't load upcoming sends.
                    <LemonButton
                        size="xsmall"
                        type="secondary"
                        onClick={loadUpcoming}
                        data-attr="messaging-hub-upcoming-retry"
                    >
                        Try again
                    </LemonButton>
                </div>
            ) : sends.length === 0 ? (
                <div className="flex flex-col items-start gap-2 py-2 text-xs text-secondary">
                    Nothing scheduled in the next 30 days.
                    <LemonButton
                        size="xsmall"
                        type="secondary"
                        onClick={onOpenCalendar}
                        data-attr="messaging-hub-plan-send"
                    >
                        Plan a send
                    </LemonButton>
                </div>
            ) : (
                <ul className="m-0 flex list-none flex-col p-0">
                    {sends.slice(0, SHOWN).map((send) => (
                        <li key={send.key}>
                            <button
                                type="button"
                                className="group/send flex w-full cursor-pointer items-center gap-2.5 rounded-md px-1.5 py-1.5 text-left hover:bg-fill-button-tertiary-hover"
                                onClick={() => openPeek({ kind: send.kind, id: send.flowId }, send.name)}
                                data-attr="messaging-hub-upcoming-send"
                            >
                                <span className="flex w-10 shrink-0 flex-col items-center rounded border bg-surface-secondary py-0.5 leading-none">
                                    <span className="text-xs font-semibold uppercase text-danger">
                                        {send.at.format('MMM')}
                                    </span>
                                    <span className="text-sm font-semibold tabular-nums">{send.at.format('D')}</span>
                                </span>
                                <span className="flex min-w-0 flex-1 flex-col leading-tight">
                                    <span className="ph-no-capture truncate text-sm font-medium" title={send.name}>
                                        {send.name}
                                    </span>
                                    <span className="truncate text-xs text-tertiary">
                                        {send.repeat
                                            ? `${send.at.format('ddd HH:mm')}, ${send.repeat}`
                                            : send.at.format('ddd HH:mm')}
                                    </span>
                                </span>
                                {send.state === 'paused' && (
                                    <LemonTag size="small" type="muted">
                                        Paused
                                    </LemonTag>
                                )}
                                {send.state === 'sending' && (
                                    <LemonTag size="small" type="highlight">
                                        Sending
                                    </LemonTag>
                                )}
                                <MessagingKindIcon kind={send.kind} size="small" />
                                <IconChevronRight className="shrink-0 text-tertiary opacity-0 group-hover/send:opacity-100" />
                            </button>
                        </li>
                    ))}
                    {sends.length > SHOWN && (
                        <li>
                            <LemonButton
                                size="xsmall"
                                type="tertiary"
                                onClick={onOpenCalendar}
                                data-attr="messaging-hub-upcoming-more"
                            >
                                {upcoming.capped
                                    ? 'More in the calendar'
                                    : `${sends.length - SHOWN} more in the calendar`}
                            </LemonButton>
                        </li>
                    )}
                </ul>
            )}
        </section>
    )
}
