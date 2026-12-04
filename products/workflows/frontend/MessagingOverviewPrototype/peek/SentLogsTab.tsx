// PROTOTYPE (throwaway): every individual send of this message. Pick one to see what happened to it.
import { useState } from 'react'

import { IconCheck, IconSearch } from '@posthog/icons'
import { LemonInput, LemonSegmentedButton, LemonTag, Link } from '@posthog/lemon-ui'

import { LINKS, LogStatus, Message, sentLogs } from '../prototypeData'
import { usePrototypeState } from '../shared/PrototypeState'

type StatusFilter = 'all' | 'engaged' | 'problems'

const STATUS_TYPE: Record<LogStatus, 'success' | 'highlight' | 'muted' | 'danger' | 'warning' | 'default'> = {
    Converted: 'success',
    Clicked: 'highlight',
    Opened: 'default',
    Delivered: 'muted',
    Sent: 'muted',
    Bounced: 'danger',
    'No device': 'warning',
    Failed: 'danger',
}

function ago(minutes: number): string {
    return minutes < 60
        ? `${minutes} min ago`
        : minutes < 1440
          ? `${Math.round(minutes / 60)} h ago`
          : `${Math.round(minutes / 1440)} d ago`
}

export function SentLogsTab({ message }: { message: Message }): JSX.Element {
    const { goal } = usePrototypeState()
    const logs = sentLogs(message, goal)
    const [search, setSearch] = useState('')
    const [filter, setFilter] = useState<StatusFilter>('all')
    const [selectedId, setSelectedId] = useState<string | null>(logs[0]?.id ?? null)
    const problems: LogStatus[] = ['Bounced', 'No device', 'Failed']
    const rows = logs.filter(
        (l) =>
            l.recipient.toLowerCase().includes(search.trim().toLowerCase()) &&
            (filter === 'all' || (filter === 'problems' ? problems.includes(l.status) : l.clicked))
    )
    const selected = logs.find((l) => l.id === selectedId) ?? null

    if (logs.length === 0) {
        return (
            <div className="rounded-lg border border-dashed p-4 text-sm text-secondary">
                This message hasn’t sent anything yet.
            </div>
        )
    }
    return (
        <div
            className="grid gap-4 @min-[48rem]/inspector:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]"
            data-attr="messaging-sent-logs"
        >
            <div className="flex min-w-0 flex-col gap-2">
                <div className="flex flex-wrap items-center gap-2">
                    <LemonInput
                        type="search"
                        size="small"
                        prefix={<IconSearch />}
                        placeholder={message.channel === 'push' ? 'Search people or devices' : 'Search recipients'}
                        value={search}
                        onChange={setSearch}
                        className="min-w-48 flex-1"
                    />
                    <LemonSegmentedButton<StatusFilter>
                        size="small"
                        value={filter}
                        onChange={setFilter}
                        options={[
                            { value: 'all', label: 'All' },
                            { value: 'engaged', label: 'Clicked' },
                            { value: 'problems', label: 'Problems' },
                        ]}
                    />
                </div>
                <div className="overflow-hidden rounded-lg border">
                    <table className="w-full text-sm">
                        <thead className="bg-surface-secondary text-left text-[11px] uppercase tracking-wide text-tertiary">
                            <tr>
                                <th className="px-3 py-2 font-semibold">Recipient</th>
                                <th className="px-3 py-2 font-semibold">Status</th>
                                <th className="px-3 py-2 text-center font-semibold">
                                    {message.channel === 'push' ? 'Tapped' : 'Opened'}
                                </th>
                                <th className="px-3 py-2 text-center font-semibold">Clicked</th>
                                <th className="px-3 py-2 text-right font-semibold">Sent</th>
                            </tr>
                        </thead>
                        <tbody>
                            {rows.map((l) => (
                                <tr
                                    key={l.id}
                                    onClick={() => setSelectedId(l.id)}
                                    className={`cursor-pointer border-t hover:bg-surface-secondary ${selectedId === l.id ? 'bg-surface-secondary' : ''}`}
                                >
                                    <td className="max-w-0 px-3 py-1.5">
                                        <div className="truncate font-mono text-xs">{l.recipient}</div>
                                        {l.reason && <div className="truncate text-[11px] text-danger">{l.reason}</div>}
                                    </td>
                                    <td className="px-3 py-1.5">
                                        <LemonTag size="small" type={STATUS_TYPE[l.status]}>
                                            {l.status}
                                        </LemonTag>
                                    </td>
                                    <td className="px-3 py-1.5 text-center text-success">
                                        {l.opened && <IconCheck />}
                                    </td>
                                    <td className="px-3 py-1.5 text-center text-success">
                                        {l.clicked && <IconCheck />}
                                    </td>
                                    <td className="whitespace-nowrap px-3 py-1.5 text-right text-xs text-tertiary">
                                        {ago(l.minutesAgo)}
                                    </td>
                                </tr>
                            ))}
                            {rows.length === 0 && (
                                <tr>
                                    <td colSpan={5} className="px-3 py-4 text-center text-xs text-tertiary">
                                        No sends match.
                                    </td>
                                </tr>
                            )}
                        </tbody>
                    </table>
                </div>
                <Link to={LINKS.transactionalLog} className="text-xs">
                    Export or open the full log
                </Link>
            </div>
            <aside className="flex flex-col gap-3 self-start rounded-lg border p-4" data-attr="messaging-log-detail">
                {selected ? (
                    <>
                        <div>
                            <div className="truncate font-mono text-sm font-semibold">{selected.recipient}</div>
                            <div className="text-xs text-tertiary">Sent {ago(selected.minutesAgo)}</div>
                        </div>
                        <ol className="m-0 flex list-none flex-col gap-0 p-0">
                            {selected.timeline.map((step, i) => (
                                <li key={i} className="relative flex gap-3 pb-3 last:pb-0">
                                    <span className="relative z-10 mt-1 size-2.5 shrink-0 rounded-full bg-accent" />
                                    {i < selected.timeline.length - 1 && (
                                        <span className="absolute left-[4px] top-3 h-full w-px bg-[var(--color-border-primary)]" />
                                    )}
                                    <span className="flex-1 text-sm">{step.label}</span>
                                    <span className="text-[11px] text-tertiary">+{step.minutesAfter} min</span>
                                </li>
                            ))}
                        </ol>
                        {selected.clicked && (
                            <Link to={LINKS.replay} className="text-xs">
                                Watch this person’s session
                            </Link>
                        )}
                    </>
                ) : (
                    <p className="m-0 text-sm text-tertiary">Pick a send to see its timeline.</p>
                )}
            </aside>
        </div>
    )
}
