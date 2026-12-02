import { useMemo } from 'react'

import { BarList, type Series } from '@posthog/quill-charts'

import type { ChartClick } from '../../chartClick'
import { categoriesFromFrames } from '../../data/frameShapes'
import type { NoOptions, VizProps } from '../../vizTypes'

function clickOf(row: Series): ChartClick {
    return { label: row.label, value: row.data[0], labels: row.meta as Record<string, string> | undefined }
}

export function BarListViz({ frames, onItemClick }: VizProps<NoOptions>): JSX.Element {
    const series = useMemo(() => categoriesFromFrames(frames).sort((a, b) => b.data[0] - a.data[0]), [frames])
    return (
        <BarList
            series={series}
            onRowClick={onItemClick && ((row) => onItemClick(clickOf(row)))}
            renderLabel={
                onItemClick &&
                ((row) => (
                    <button
                        type="button"
                        className="truncate cursor-pointer text-left hover:underline"
                        data-attr="dashboard-v2-bar-list-item"
                        onClick={() => onItemClick(clickOf(row))}
                    >
                        {row.label}
                    </button>
                ))
            }
        />
    )
}
