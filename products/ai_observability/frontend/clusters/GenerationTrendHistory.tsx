import { useValues } from 'kea'
import { useState } from 'react'

import { LemonSelect, LemonTable } from '@posthog/lemon-ui'

import { teamLogic } from 'scenes/teamLogic'

import type { GenerationTrendDayApi } from '../generated/api.schemas'
import { generationTrendHistoryLogic } from './generationTrendHistoryLogic'

export function GenerationTrendHistory(): JSX.Element | null {
    const { currentTeamIdStrict } = useValues(teamLogic)
    const { history } = useValues(generationTrendHistoryLogic({ teamId: String(currentTeamIdStrict) }))
    return history.length ? <GenerationTrendTable history={history} /> : null
}

export function GenerationTrendTable({ history }: { history: GenerationTrendDayApi[] }): JSX.Element {
    const [selection, setSelection] = useState('')
    const options = new Map<string, { jobId: string; value: string; label: string }>()
    for (const day of history) {
        for (const group of day.groups) {
            options.set(group.id, { jobId: day.job_id, value: group.id, label: `${day.job_name} · ${group.title}` })
        }
    }
    const selected = options.get(selection) ?? options.values().next().value
    const days = history.filter((day) => day.job_id === selected?.jobId).sort((a, b) => a.day.localeCompare(b.day))
    return (
        <details className="rounded border bg-surface-primary p-3">
            <summary className="cursor-pointer font-semibold">Generation trends</summary>
            {selected ? (
                <div className="space-y-3 mt-3">
                    <LemonSelect
                        aria-label="Generation group"
                        value={selected.value}
                        options={[...options.values()]}
                        onChange={setSelection}
                    />
                    <div className="text-muted text-sm">
                        Share of sampled generations in this group each UTC day. Unassigned generations are included in
                        the sample.
                    </div>
                    <LemonTable
                        size="small"
                        rowKey="day"
                        dataSource={days.map((day) => ({
                            ...day,
                            count: day.groups.find((group) => group.id === selected.value)?.count ?? 0,
                        }))}
                        columns={[
                            { title: 'Day', dataIndex: 'day' },
                            { title: 'In group', render: (_, day) => (day.clustered ? day.count : '—') },
                            { title: 'Sampled', dataIndex: 'sampled' },
                            {
                                title: 'Share',
                                render: (_, day) =>
                                    day.clustered ? (
                                        <div className="flex items-center gap-2">
                                            {((100 * day.count) / day.sampled).toFixed(1)}%
                                            <progress
                                                className="hidden @lg:block w-16"
                                                aria-label="Share of sample"
                                                value={day.count}
                                                max={day.sampled}
                                            />
                                        </div>
                                    ) : (
                                        'Too few samples'
                                    ),
                            },
                        ]}
                    />
                </div>
            ) : (
                <p className="mt-2 mb-0">No groups detected in the sampled days.</p>
            )}
        </details>
    )
}
