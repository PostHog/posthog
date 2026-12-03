import './BarListView.css'

import { useMemo } from 'react'

import { BarList, type Series } from '@posthog/quill-charts'

import { clickFromSeries } from '../../chartClick'
import type { ChartProps } from '../../chartTypeDefinition'
import { largestFirst } from '../../data/frameShapes'

export function BarListView({ data, onItemClick }: ChartProps<Series[], unknown>): JSX.Element {
    const series = useMemo(() => largestFirst(data), [data])
    return (
        <BarList
            series={series}
            onRowClick={onItemClick && ((row) => onItemClick(clickFromSeries(row)))}
            renderLabel={
                onItemClick &&
                ((row) => (
                    <button
                        type="button"
                        className="BarListView__label"
                        data-attr="dashboard-v2-bar-list-item"
                        onClick={() => onItemClick(clickFromSeries(row))}
                    >
                        {row.label}
                    </button>
                ))
            }
        />
    )
}
