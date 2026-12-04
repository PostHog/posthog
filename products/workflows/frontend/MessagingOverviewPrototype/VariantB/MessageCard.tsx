// PROTOTYPE (throwaway): Variant B's message card in the left list.
import { Message, formatNumber, liftX, messageStats, pct } from '../prototypeData'
import { Delta } from '../shared/Delta'
import { ChannelIcon, MessageTags } from '../shared/MessageTags'
import { usePrototypeState } from '../shared/PrototypeState'
import { Sparkline } from '../shared/Sparkline'

function Stat({
    label,
    value,
    help,
    danger,
}: {
    label: string
    value: React.ReactNode
    help: string
    danger?: boolean
}): JSX.Element {
    return (
        <div className="min-w-0" title={help}>
            <div className="text-[10px] uppercase tracking-wide text-tertiary">{label}</div>
            <div className={`text-sm font-semibold tabular-nums ${danger ? 'text-danger' : ''}`}>{value}</div>
        </div>
    )
}

export function MessageCard({ message }: { message: Message }): JSX.Element {
    const { timeframe, goal, selectedId, select } = usePrototypeState()
    const stats = messageStats(message, timeframe, goal)
    const isPush = message.channel === 'push'
    const selected = selectedId === message.id
    return (
        <button
            type="button"
            onClick={() => select(message.id)}
            className={`flex w-full cursor-pointer flex-col gap-2 rounded-lg border bg-surface-primary p-3 text-left transition-colors hover:border-accent ${selected ? 'border-accent ring-2 ring-accent/30' : ''}`}
            data-attr="messaging-message-card"
        >
            <div className="flex items-start gap-2">
                <ChannelIcon message={message} className="mt-0.5 shrink-0 text-lg text-secondary" />
                <div className="min-w-0 flex-1">
                    <div className="truncate font-semibold">{message.name}</div>
                    <div className="truncate text-xs text-tertiary">
                        {message.sourceName}
                        {message.schedule ? ` · ${message.schedule}` : ''}
                    </div>
                </div>
                {stats.sent > 0 && (
                    <span className="shrink-0 rounded bg-success-highlight px-1.5 py-0.5 text-xs font-semibold text-success">
                        {pct(stats.conversionRate)} · {liftX(stats.convClicked, stats.convNoClick)}
                    </span>
                )}
            </div>
            <MessageTags message={message} />
            {stats.sent > 0 ? (
                <div className="grid grid-cols-[repeat(4,minmax(0,1fr))_minmax(0,1.4fr)] items-end gap-3">
                    <Stat
                        label="Sent"
                        value={
                            <span className="flex items-baseline gap-1">
                                {formatNumber(stats.sent)} <Delta current={stats.sent} previous={stats.prevSent} />
                            </span>
                        }
                        help="Messages sent in this timeframe, against the period before."
                    />
                    <Stat
                        label={isPush ? 'No device' : 'Bounce'}
                        value={isPush ? pct(stats.noDevice / stats.sent, 0) : pct(stats.bounceRate)}
                        help={isPush ? 'People with no registered phone.' : 'Emails the inbox refused.'}
                        danger={message.anomaly?.kind === 'bounce_spike' || message.anomaly?.kind === 'no_device_jump'}
                    />
                    <Stat
                        label={isPush ? 'Tap' : 'Open'}
                        value={pct(stats.openRate, 0)}
                        help={isPush ? 'Share of pushes tapped.' : 'Share of delivered emails opened.'}
                    />
                    <Stat
                        label="Click"
                        value={pct(stats.clickRate)}
                        help="Share of delivered with a click or tap."
                        danger={message.anomaly?.kind === 'click_drop'}
                    />
                    <Sparkline values={stats.series.map((p) => p.sent)} height={28} />
                </div>
            ) : (
                <div className="text-xs text-tertiary">No sends in this timeframe.</div>
            )}
        </button>
    )
}
