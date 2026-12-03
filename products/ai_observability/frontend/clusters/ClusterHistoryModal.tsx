import { LemonButton, LemonModal } from '@posthog/lemon-ui'

import { dayjs } from 'lib/dayjs'

import type { GenerationTrendDayApi, GenerationTrendGroupApi } from '../generated/api.schemas'

export function ClusterHistoryModal({
    group,
    days,
    selected,
    onSelect,
    onClose,
}: {
    group: GenerationTrendGroupApi
    days: GenerationTrendDayApi[]
    selected: string
    onSelect: (day: GenerationTrendDayApi) => void
    onClose: () => void
}): JSX.Element {
    return (
        <LemonModal
            isOpen
            onClose={onClose}
            title={group.title}
            width={520}
            description={`Share of sampled ${days[0]?.analysis_level === 'trace' ? 'traces' : 'generations'} · First seen ${dayjs.utc(group.first_seen).format('MMM D, YYYY')}`}
        >
            <div className="divide-y">
                {days
                    .filter((d) => d.day >= group.first_seen)
                    .map((day) => {
                        const count = day.groups.find((g) => g.id === group.id)?.count ?? 0
                        const share = day.clustered && day.sampled ? (100 * count) / day.sampled : null
                        return (
                            <div key={day.day} className="flex items-center gap-3 py-1">
                                <div className="flex w-24 shrink-0 items-center">
                                    {day.day === selected ? (
                                        <span aria-current="date" className="flex items-center gap-1 font-semibold">
                                            {dayjs.utc(day.day).format('MMM D')}
                                            <span className="text-xs text-muted font-normal">Viewing</span>
                                        </span>
                                    ) : (
                                        <LemonButton
                                            size="xsmall"
                                            type="secondary"
                                            data-attr="cluster-history-select-date"
                                            onClick={() => onSelect(day)}
                                        >
                                            {dayjs.utc(day.day).format('MMM D')}
                                        </LemonButton>
                                    )}
                                </div>
                                {share === null ? (
                                    <span className="text-xs text-muted">Too few samples</span>
                                ) : (
                                    <>
                                        <div className="h-2 flex-1 rounded bg-fill-secondary" aria-hidden>
                                            <div className="h-full rounded bg-primary" style={{ width: `${share}%` }} />
                                        </div>
                                        <span className="w-12 text-right font-medium tabular-nums">
                                            {share.toFixed(1)}%
                                        </span>
                                        <span className="w-20 text-right text-xs text-muted tabular-nums">
                                            {count} of {day.sampled}
                                        </span>
                                    </>
                                )}
                            </div>
                        )
                    })}
            </div>
        </LemonModal>
    )
}
