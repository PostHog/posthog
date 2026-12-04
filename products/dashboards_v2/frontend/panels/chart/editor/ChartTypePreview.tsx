import './ChartTypePreview.css'

import { Suspense } from 'react'

import type { DataFrame } from '../../../query/queryTypes'
import { ErrorBoundary, PANEL_ERROR_TAG } from '../../core/ErrorBoundary'
import { hasNoValues } from '../ChartPanel'
import { ChartPreviewContext } from '../chartPreviewContext'
import { SAMPLE_FRAMES } from '../data/sampleFrames'
import type { VizDefinition } from '../vizTypes'

function NoFit(): JSX.Element {
    return <span className="ChartTypePreview__message">Can't show this data</span>
}

/**
 * A small, still picture of `frames` drawn as `viz` with `options`, or of sample data without frames.
 */
export function ChartTypePreview({
    viz,
    frames = SAMPLE_FRAMES,
    options: chartOptions,
}: {
    viz: VizDefinition
    frames?: DataFrame[]
    options: unknown
}): JSX.Element {
    const parsed = viz.optionsSchema.safeParse(chartOptions ?? {})
    if (!parsed.success) {
        return <NoFit />
    }
    const options = parsed.data
    const isEmpty = viz.isEmpty ?? hasNoValues
    const Loading = viz.Loading
    return (
        <span className="ChartTypePreview">
            {isEmpty(frames, options) ? (
                <NoFit />
            ) : (
                // Drawn at twice the size and scaled down, so it looks like a tile rather than a cramped chart.
                <span className="ChartTypePreview__canvas">
                    <ErrorBoundary resetKey={frames} tag={PANEL_ERROR_TAG} fallback={<NoFit />}>
                        <Suspense fallback={Loading ? <Loading options={options} /> : null}>
                            <ChartPreviewContext.Provider value>
                                <viz.Component frames={frames} options={options} />
                            </ChartPreviewContext.Provider>
                        </Suspense>
                    </ErrorBoundary>
                </span>
            )}
        </span>
    )
}
