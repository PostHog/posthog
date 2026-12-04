// PROTOTYPE (throwaway): what changed for the worse. Click one to open the message.
import { IconWarning } from '@posthog/icons'

import { MESSAGES, matchesFilters } from '../prototypeData'
import { ChannelIcon } from './MessageTags'
import { usePrototypeState } from './PrototypeState'

export function AnomalyList({ layout = 'list' }: { layout?: 'list' | 'strip' }): JSX.Element {
    const { channel, source, select } = usePrototypeState()
    const items = MESSAGES.filter((m) => m.anomaly && matchesFilters(m, channel, source))
    if (layout === 'strip') {
        return (
            <div className="flex flex-wrap items-stretch gap-2" data-attr="messaging-anomalies">
                <div className="flex items-center gap-1.5 pr-1 text-sm font-semibold">
                    <IconWarning className="text-warning" /> Needs attention
                    <span className="text-xs font-normal text-tertiary">({items.length})</span>
                </div>
                {items.length === 0 && <span className="self-center text-xs text-tertiary">Nothing unusual.</span>}
                {items.map((m) => (
                    <button
                        key={m.id}
                        type="button"
                        onClick={() => select(m.id)}
                        className="flex min-w-0 max-w-[26rem] flex-1 cursor-pointer items-start gap-2 rounded-lg border border-danger/40 bg-danger-highlight px-3 py-2 text-left hover:border-danger"
                    >
                        <ChannelIcon message={m} className="mt-0.5 shrink-0 text-danger" />
                        <span className="min-w-0">
                            <span className="block truncate text-sm font-semibold">
                                {m.anomaly?.title} · {m.name}
                            </span>
                            <span className="line-clamp-2 block text-xs text-secondary">{m.anomaly?.detail}</span>
                        </span>
                    </button>
                ))}
            </div>
        )
    }
    return (
        <section
            className="flex h-full flex-col gap-3 rounded-lg border bg-surface-primary p-4"
            data-attr="messaging-anomalies"
        >
            <div>
                <div className="flex items-center gap-2">
                    <IconWarning className="text-lg text-warning" />
                    <h3 className="m-0 text-sm font-semibold">Anomalies and drop-offs</h3>
                </div>
                <p className="m-0 mt-0.5 text-xs text-secondary">
                    Messages whose bounces, clicks or reach changed sharply against their own recent average.
                </p>
            </div>
            {items.length === 0 ? (
                <p className="m-0 text-xs text-tertiary">Nothing unusual for these filters.</p>
            ) : (
                <ul className="m-0 flex list-none flex-col gap-2 p-0">
                    {items.map((m) => (
                        <li key={m.id}>
                            <button
                                type="button"
                                onClick={() => select(m.id)}
                                className="flex w-full cursor-pointer items-start gap-2 rounded border p-2 text-left hover:bg-surface-secondary"
                            >
                                <ChannelIcon message={m} className="mt-0.5 shrink-0 text-danger" />
                                <span className="min-w-0">
                                    <span className="block text-sm font-semibold">
                                        {m.anomaly?.title} · <span className="font-normal">{m.name}</span>
                                    </span>
                                    <span className="block text-xs text-secondary">{m.anomaly?.detail}</span>
                                </span>
                            </button>
                        </li>
                    ))}
                </ul>
            )}
        </section>
    )
}
