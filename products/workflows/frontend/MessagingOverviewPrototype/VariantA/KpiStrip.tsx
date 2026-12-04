// PROTOTYPE (throwaway): one reconciled set of 30-day numbers, filterable by where the email came from.
import { useState } from 'react'

import { LemonSegmentedButton } from '@posthog/lemon-ui'

import {
    KPIS,
    KPI_DEFINITIONS,
    Kpis,
    SOURCE_FILTER_OPTIONS,
    SourceFilter,
    formatNumber,
    percent,
} from '../prototypeData'

const ORDER: (keyof Kpis)[] = ['sent', 'delivered', 'opened', 'clicked']
const LABEL: Record<keyof Kpis, string> = { sent: 'Sent', delivered: 'Delivered', opened: 'Opened', clicked: 'Clicked' }

export function KpiStrip(): JSX.Element {
    const [source, setSource] = useState<SourceFilter>('all')
    const kpis = KPIS[source]
    return (
        <section className="flex flex-col gap-2">
            <div className="flex flex-wrap items-center justify-between gap-2">
                <h3 className="m-0 text-base font-semibold">Last 30 days</h3>
                <LemonSegmentedButton<SourceFilter>
                    size="small"
                    value={source}
                    onChange={setSource}
                    options={SOURCE_FILTER_OPTIONS}
                />
            </div>
            <div className="grid grid-cols-2 gap-3 @min-[60rem]/main-content:grid-cols-4">
                {ORDER.map((key) => (
                    <div key={key} className="rounded border bg-surface-primary p-3">
                        <div className="text-xs font-semibold text-secondary">{LABEL[key]}</div>
                        <div className="flex items-baseline gap-2">
                            <span className="text-2xl font-semibold">{formatNumber(kpis[key])}</span>
                            {key !== 'sent' && (
                                <span className="text-sm text-secondary">
                                    {percent(kpis[key], key === 'delivered' ? kpis.sent : kpis.delivered)}
                                </span>
                            )}
                        </div>
                        <div className="text-xs text-secondary">{KPI_DEFINITIONS[key]}</div>
                    </div>
                ))}
            </div>
            <p className="m-0 text-xs text-tertiary">
                These numbers count the same emails as the table below, so workflows, broadcasts and transactional
                emails add up to All.
            </p>
        </section>
    )
}
