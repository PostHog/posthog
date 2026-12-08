import './BarListViz.css'

import { useMemo } from 'react'

import { BarList } from '@posthog/quill-charts'

import { clickFromSeries } from '../../chartClick'
import { categoriesFromFrames, largestFirst } from '../../data/frameShapes'
import type { NoOptions, VizProps } from '../../vizTypes'

export function BarListViz({ frames, onItemClick }: VizProps<NoOptions>): JSX.Element {
    const series = useMemo(() => largestFirst(categoriesFromFrames(frames)), [frames])
    // Row labels are raw event values, such as screen names, and quill also puts them in each row's `title`. These
    // classes keep them out of session replay and out of the element chain that autocapture records.
    return (
        <div className="BarListViz ph-replay-block ph-no-capture">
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
