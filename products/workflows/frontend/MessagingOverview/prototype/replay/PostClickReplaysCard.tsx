// PROTOTYPE (throwaway): the overview card of recent clicked emails and the sessions they led to. Each row opens the
// journey in the drawer. A project with no clicked email yet shows invented sample journeys, marked as such.
import { useValues } from 'kea'
import { useEffect, useMemo, useState } from 'react'

import { IconArrowRight, IconPlayFilled } from '@posthog/icons'
import { LemonButton, LemonSkeleton, LemonTag } from '@posthog/lemon-ui'

import { dayjs } from 'lib/dayjs'
import { projectLogic } from 'scenes/projectLogic'

import { transactionalEmailLogList } from 'products/messaging/frontend/generated/api'
import type { TransactionalEmailLogEntryApi } from 'products/messaging/frontend/generated/api.schemas'
import type { MessagingFilterOptionApi } from 'products/workflows/frontend/generated/api.schemas'

import { useOpenMessage } from '../OpenMessage'
import { setPrototypeParams } from '../prototypeParams'
import { JourneyInput, buildJourney } from './replayJourney'

const SHOWN = 4

function sampleInputs(options: MessagingFilterOptionApi[]): JourneyInput[] {
    const names = options.length ? options.map((option) => option.name) : ['Welcome email']
    return ['ana', 'ben', 'cleo', 'dev'].map((who, index) => ({
        sendId: `sample-${who}-${index}`,
        recipient: `${who}@example.com`,
        messageName: names[index % names.length],
        sentAt: dayjs()
            .subtract(index * 5 + 2, 'hour')
            .toISOString(),
        sendingDomain: 'example.com',
        opened: true,
        clicked: true,
        sample: true,
    }))
}

export function PostClickReplaysCard({
    options,
    className,
}: {
    options: MessagingFilterOptionApi[]
    className?: string
}): JSX.Element {
    const { currentProjectId } = useValues(projectLogic)
    const { open } = useOpenMessage()
    const [entries, setEntries] = useState<TransactionalEmailLogEntryApi[] | null>(null)

    useEffect(() => {
        if (!currentProjectId) {
            return
        }
        let cancelled = false
        transactionalEmailLogList(String(currentProjectId), {
            date_from: dayjs().subtract(30, 'day').toISOString(),
            date_to: dayjs().toISOString(),
            limit: 100,
        })
            .then((page) => !cancelled && setEntries([...page.results]))
            .catch(() => !cancelled && setEntries([]))
        return () => {
            cancelled = true
        }
    }, [currentProjectId])

    const names = useMemo(() => new Map(options.map((option) => [option.workflow_id, option.name])), [options])
    const inputs: JourneyInput[] | null = useMemo(() => {
        if (entries === null) {
            return null
        }
        const clicked = entries
            .filter((entry) => entry.clicked)
            .slice(0, SHOWN)
            .map(
                (entry): JourneyInput => ({
                    sendId: entry.message_id,
                    recipient: entry.recipient,
                    messageName: names.get(entry.workflow_id) ?? entry.template_name ?? 'Email',
                    sentAt: entry.created_at,
                    sendingDomain: entry.sending_domain,
                    opened: entry.opened,
                    clicked: true,
                    sample: false,
                })
            )
        return clicked.length ? clicked : sampleInputs(options)
    }, [entries, names, options])
    const sample = !!inputs?.[0]?.sample

    return (
        <section
            className={`flex min-w-0 flex-col gap-3 rounded-lg border bg-surface-primary p-4 ${className ?? ''}`}
            data-attr="prototype-replays-card"
        >
            <div className="flex items-center gap-2">
                <h3 className="m-0 text-base font-semibold">Post-click session replays</h3>
                <LemonTag type="caution" size="small">
                    {sample ? 'Sample journeys' : 'Preview data after the click'}
                </LemonTag>
                <LemonButton
                    size="xsmall"
                    type="tertiary"
                    sideIcon={<IconArrowRight />}
                    className="ml-auto"
                    onClick={() =>
                        setPrototypeParams(
                            { section: 'activity', aview: 'replays', aq: 'replay:available', as: '' },
                            {
                                push: true,
                            }
                        )
                    }
                    data-attr="prototype-replays-see-all"
                >
                    See all in Activity
                </LemonButton>
            </div>
            <span className="text-xs text-secondary">
                What people did after they clicked a link in your email. Recipients are masked.
            </span>
            {inputs === null ? (
                <div className="flex flex-col gap-2">
                    {Array.from({ length: SHOWN }, (_, index) => (
                        <LemonSkeleton key={index} className="h-12 w-full" />
                    ))}
                </div>
            ) : (
                <ul className="m-0 flex list-none flex-col divide-y p-0">
                    {inputs.map((input) => {
                        const journey = buildJourney(input)
                        const pages = journey.steps.filter((step) => step.kind === 'page').length
                        return (
                            <li
                                key={input.sendId}
                                className="flex items-center gap-3 py-2"
                                data-attr="prototype-replay-row"
                            >
                                <div className="flex min-w-0 flex-1 flex-col">
                                    <span className="truncate text-sm font-medium" title={input.messageName}>
                                        {input.messageName}
                                    </span>
                                    <span className="truncate text-xs text-secondary">
                                        {journey.maskedRecipient} · opened → clicked → {pages} pages
                                    </span>
                                </div>
                                <LemonTag type={journey.outcome === 'converted' ? 'success' : 'warning'} size="small">
                                    {journey.outcome === 'converted' ? 'Converted' : 'Dropped'}
                                </LemonTag>
                                <LemonButton
                                    size="small"
                                    type="secondary"
                                    icon={<IconPlayFilled />}
                                    onClick={() =>
                                        open({
                                            view: 'journey',
                                            id: input.sendId,
                                            name: `${input.messageName} · what the click led to`,
                                            journey: input,
                                        })
                                    }
                                    data-attr="prototype-replay-watch"
                                >
                                    Watch replay
                                </LemonButton>
                            </li>
                        )
                    })}
                </ul>
            )}
        </section>
    )
}
