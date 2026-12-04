// PROTOTYPE (throwaway): messages ranked by activation lift, each one click away from a copy.
import { IconCopy, IconTrending } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { formatNumber, pct } from '../prototypeData'
import { topPerformers } from './insights'
import { ChannelIcon } from './MessageTags'
import { usePrototypeState } from './PrototypeState'

export function TopPerformers({
    limit = 4,
    title = 'Best performers',
}: {
    limit?: number
    title?: string
}): JSX.Element {
    const { visible, timeframe, goal, select, createSimilar } = usePrototypeState()
    const ranked = topPerformers(visible, timeframe, goal, limit)
    return (
        <section
            className="flex h-full flex-col gap-3 rounded-lg border bg-surface-primary p-4"
            data-attr="messaging-top-performers"
        >
            <div>
                <div className="flex items-center gap-2">
                    <IconTrending className="text-lg text-success" />
                    <h3 className="m-0 text-sm font-semibold">{title}</h3>
                </div>
                <p className="m-0 mt-0.5 text-xs text-secondary">
                    Ranked by activation lift: how much more often people who clicked did <code>{goal}</code> than
                    people who didn’t.
                </p>
            </div>
            {ranked.length === 0 ? (
                <p className="m-0 text-xs text-tertiary">No messages with sends match these filters.</p>
            ) : (
                <ol className="m-0 flex list-none flex-col gap-1 p-0">
                    {ranked.map((r, index) => (
                        <li
                            key={r.message.id}
                            className="flex cursor-pointer items-start gap-2 rounded px-2 py-2 hover:bg-surface-secondary"
                            onClick={() => select(r.message.id)}
                        >
                            <span className="mt-0.5 w-4 text-xs text-tertiary tabular-nums">{index + 1}</span>
                            <ChannelIcon message={r.message} className="mt-0.5 shrink-0 text-secondary" />
                            <div className="flex min-w-0 flex-1 flex-col gap-1">
                                <div className="text-sm font-medium leading-tight">{r.message.name}</div>
                                <div className="flex flex-wrap items-center gap-2">
                                    <span className="rounded bg-success-highlight px-1.5 py-0.5 text-xs font-semibold text-success tabular-nums">
                                        {r.lift.toFixed(1)}× lift
                                    </span>
                                    <span className="text-[11px] text-tertiary">
                                        {formatNumber(r.stats.converted)} converted · {pct(r.stats.conversionRate)} of
                                        delivered
                                    </span>
                                    <LemonButton
                                        size="xsmall"
                                        type="secondary"
                                        icon={<IconCopy />}
                                        className="ml-auto"
                                        onClick={(event) => {
                                            event.stopPropagation()
                                            createSimilar(r.message)
                                        }}
                                    >
                                        Create similar
                                    </LemonButton>
                                </div>
                            </div>
                        </li>
                    ))}
                </ol>
            )}
        </section>
    )
}
