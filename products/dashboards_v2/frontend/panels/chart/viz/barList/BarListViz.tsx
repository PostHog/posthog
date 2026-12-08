import './BarListViz.css'

import { useMemo } from 'react'

import { BarList } from '@posthog/quill-charts'

import { clickFromSeries } from '../../chartClick'
import { categoriesFromFrames, largestFirst } from '../../data/frameShapes'
import type { NoOptions, VizProps } from '../../vizTypes'

export function BarListViz({ frames, onItemClick }: VizProps<NoOptions>): JSX.Element {
    const series = useMemo(() => largestFirst(categoriesFromFrames(frames)), [frames])
    // Row labels are raw event values, such as screen names. `ph-replay-block` keeps them out of session replay and still
    // lets autocapture record clicks on the rows.
    return (
        <div className="BarListViz ph-replay-block">
            <BarList
                series={series}
                onRowClick={onItemClick && ((row) => onItemClick(clickFromSeries(row)))}
                renderLabel={
                    onItemClick &&
                    ((row) => (
                        <button
                            type="button"
                            className="BarListViz__label"
                            data-attr="dashboard-v2-bar-list-item"
                            onClick={() => onItemClick(clickFromSeries(row))}
                        >
                            {row.label}
                        </button>
                    ))
                }
            />
        </div>
    )
}
