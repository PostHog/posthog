// PROTOTYPE (throwaway): Variant C's grid of active messages, grouped by status.
import { GROUPS, formatNumber, messageStats, pct } from '../prototypeData'
import { Delta } from '../shared/Delta'
import { ChannelIcon, MessageTags } from '../shared/MessageTags'
import { usePrototypeState } from '../shared/PrototypeState'

export function MessagesGrid(): JSX.Element {
    const { visible, timeframe, goal, select } = usePrototypeState()
    return (
        <section className="flex flex-col gap-4" data-attr="messaging-messages-grid">
            <div>
                <h3 className="m-0 text-base font-semibold">Messages</h3>
                <p className="m-0 text-xs text-secondary">Click a message to see its preview, funnel and replays.</p>
            </div>
            {GROUPS.filter((g) => g.value !== 'paused').map((group) => {
                const items = visible.filter(
                    (m) => m.group === group.value || (group.value === 'draft' && m.group === 'paused')
                )
                if (items.length === 0) {
                    return null
                }
                return (
                    <div key={group.value} className="flex flex-col gap-2">
                        <h4 className="m-0 text-xs font-semibold uppercase tracking-wide text-tertiary">
                            {group.value === 'draft' ? 'Paused and drafts' : group.label} · {items.length}
                        </h4>
                        <div className="grid gap-3 @min-[48rem]/main-content:grid-cols-2 @min-[72rem]/main-content:grid-cols-4">
                            {items.map((m) => {
                                const stats = messageStats(m, timeframe, goal)
                                return (
                                    <button
                                        key={m.id}
                                        type="button"
                                        onClick={() => select(m.id)}
                                        className={`flex cursor-pointer flex-col gap-2 rounded-lg border bg-surface-primary p-3 text-left hover:border-accent ${m.anomaly ? 'border-danger/50' : ''}`}
                                    >
                                        <div className="flex items-start gap-2">
                                            <ChannelIcon message={m} className="mt-0.5 shrink-0 text-secondary" />
                                            <span className="min-w-0 flex-1 truncate font-semibold">{m.name}</span>
                                        </div>
                                        <MessageTags message={m} />
                                        {stats.sent > 0 ? (
                                            <div className="mt-auto flex items-end justify-between gap-2">
                                                <div title="Sent in this timeframe, against the period before">
                                                    <div className="text-[10px] uppercase tracking-wide text-tertiary">
                                                        Sent
                                                    </div>
                                                    <div className="text-sm font-semibold tabular-nums">
                                                        {formatNumber(stats.sent)}{' '}
                                                        <Delta current={stats.sent} previous={stats.prevSent} />
                                                    </div>
                                                </div>
                                                <div title="Share of delivered with a click or tap">
                                                    <div className="text-[10px] uppercase tracking-wide text-tertiary">
                                                        Click
                                                    </div>
                                                    <div className="text-sm font-semibold tabular-nums">
                                                        {pct(stats.clickRate)}
                                                    </div>
                                                </div>
                                                <div title={`Share of delivered that did ${goal} after a click`}>
                                                    <div className="text-[10px] uppercase tracking-wide text-tertiary">
                                                        Converted
                                                    </div>
                                                    <div className="text-sm font-semibold tabular-nums text-success">
                                                        {pct(stats.conversionRate)}
                                                    </div>
                                                </div>
                                            </div>
                                        ) : (
                                            <div className="mt-auto text-xs text-tertiary">
                                                {m.schedule ?? 'No sends in this timeframe'}
                                            </div>
                                        )}
                                    </button>
                                )
                            })}
                        </div>
                    </div>
                )
            })}
        </section>
    )
}
