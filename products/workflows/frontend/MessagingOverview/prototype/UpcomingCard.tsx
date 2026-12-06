// PROTOTYPE (throwaway): a short preview of the send calendar on the dashboard. It reads the real send calendar
// endpoint and drills into the real SendCalendar.
import clsx from 'clsx'
import { useValues } from 'kea'
import { useEffect, useState } from 'react'

import { IconArrowRight, IconCalendar, IconChevronRight } from '@posthog/icons'
import { LemonButton, LemonSkeleton, LemonTag } from '@posthog/lemon-ui'

import { dayjs } from 'lib/dayjs'
import { teamLogic } from 'scenes/teamLogic'

import { hogFlowsSendCalendarRetrieve } from 'products/workflows/frontend/generated/api'

import { CalendarSend, calendarSendsForFlow } from '../../SendCalendar/sendCalendarUtils'
import { MessagingKindIcon } from '../MessagingKindIcon'
import { useOpenMessage } from './OpenMessage'

const SHOWN = 4

export function UpcomingCard({
    onOpenCalendar,
    className,
}: {
    onOpenCalendar: () => void
    className?: string
}): JSX.Element {
    const { currentTeamId } = useValues(teamLogic)
    const { open } = useOpenMessage()
    const [sends, setSends] = useState<CalendarSend[] | null>(null)
    const [failed, setFailed] = useState(false)

    useEffect(() => {
        if (!currentTeamId) {
            return
        }
        let cancelled = false
        const now = dayjs()
        const range = { start: now, end: now.add(30, 'day') }
        hogFlowsSendCalendarRetrieve(String(currentTeamId), {
            start: range.start.toISOString(),
            end: range.end.toISOString(),
        })
            .then((flows) => {
                if (!cancelled) {
                    const upcoming = flows
                        .flatMap((flow) => calendarSendsForFlow(flow, range, now, 3))
                        .filter(
                            (send) => send.state === 'planned' || send.state === 'paused' || send.state === 'sending'
                        )
                        .sort((a, b) => a.at.valueOf() - b.at.valueOf())
                    setSends(upcoming)
                }
            })
            .catch(() => !cancelled && setFailed(true))
        return () => {
            cancelled = true
        }
    }, [currentTeamId])

    return (
        <section
            className={clsx('flex min-w-0 flex-col gap-2 rounded-lg border bg-surface-primary p-4', className)}
            data-attr="prototype-upcoming"
        >
            <div className="flex items-center gap-2">
                <IconCalendar className="text-secondary" />
                <h3 className="m-0 text-sm font-semibold">Upcoming</h3>
                {sends && sends.length > 0 && (
                    <span className="text-xs text-tertiary">{`${sends.length} in the next 30 days`}</span>
                )}
                <LemonButton
                    size="xsmall"
                    type="tertiary"
                    sideIcon={<IconArrowRight />}
                    onClick={onOpenCalendar}
                    className="ml-auto"
                    data-attr="prototype-open-calendar"
                >
                    Calendar
                </LemonButton>
            </div>
            {sends === null && !failed ? (
                <div className="flex flex-col gap-2">
                    <LemonSkeleton className="h-9 w-full" />
                    <LemonSkeleton className="h-9 w-full" />
                    <LemonSkeleton className="h-9 w-full" />
                </div>
            ) : failed ? (
                <span className="text-xs text-secondary">Couldn't load the calendar.</span>
            ) : sends!.length === 0 ? (
                <div className="flex flex-col items-start gap-2 py-2 text-xs text-secondary">
                    Nothing scheduled in the next 30 days.
                    <LemonButton size="xsmall" type="secondary" onClick={onOpenCalendar}>
                        Plan a send
                    </LemonButton>
                </div>
            ) : (
                <ul className="m-0 flex list-none flex-col p-0">
                    {sends!.slice(0, SHOWN).map((send) => (
                        <li key={send.key}>
                            <button
                                type="button"
                                className="group/send flex w-full cursor-pointer items-center gap-2.5 rounded-md px-1.5 py-1.5 text-left hover:bg-fill-button-tertiary-hover"
                                onClick={() =>
                                    open(
                                        send.kind === 'broadcast'
                                            ? { view: 'broadcast', id: send.flowId, name: send.name }
                                            : { view: 'workflow', id: send.flowId, name: send.name, kind: 'workflow' }
                                    )
                                }
                                data-attr="prototype-upcoming-send"
                            >
                                <span className="flex w-10 shrink-0 flex-col items-center rounded border bg-surface-secondary py-0.5 leading-none">
                                    <span className="text-[9px] font-semibold uppercase text-danger">
                                        {send.at.format('MMM')}
                                    </span>
                                    <span className="text-sm font-semibold tabular-nums">{send.at.format('D')}</span>
                                </span>
                                <span className="flex min-w-0 flex-1 flex-col leading-tight">
                                    <span className="flex min-w-0 items-center gap-1.5">
                                        <span className="truncate text-sm font-medium">{send.name}</span>
                                    </span>
                                    <span className="truncate text-xs text-tertiary">
                                        {`${send.at.format('ddd HH:mm')}${send.repeat ? ` · ${send.repeat}` : ''}`}
                                    </span>
                                </span>
                                {send.state === 'paused' && (
                                    <LemonTag size="small" type="muted">
                                        Paused
                                    </LemonTag>
                                )}
                                <span className="scale-75">
                                    <MessagingKindIcon kind={send.kind} />
                                </span>
                                <IconChevronRight className="shrink-0 text-tertiary opacity-0 group-hover/send:opacity-100" />
                            </button>
                        </li>
                    ))}
                    {sends!.length > SHOWN && (
                        <li>
                            <button
                                type="button"
                                className="cursor-pointer px-1.5 pt-1 text-xs font-medium text-link hover:underline"
                                onClick={onOpenCalendar}
                            >
                                {`${sends!.length - SHOWN} more in the calendar`}
                            </button>
                        </li>
                    )}
                </ul>
            )}
        </section>
    )
}
