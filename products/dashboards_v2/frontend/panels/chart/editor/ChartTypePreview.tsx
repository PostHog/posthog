import './ChartTypePreview.css'

import { Suspense } from 'react'

import { Badge } from '@posthog/quill'

import type { DataFrame } from '../../../query/queryTypes'
import { ErrorBoundary, PANEL_ERROR_TAG } from '../../core/ErrorBoundary'
import { hasNoValues } from '../ChartPanel'
import { ChartPreviewContext } from '../chartPreviewContext'
import { SAMPLE_FRAMES } from '../data/sampleFrames'
import type { VizDefinition } from '../vizTypes'

function NoFit(): JSX.Element {
    return <span className="ChartTypePreview__message">Can't show this data</span>
}

export function ChartTypePreview({
    viz,
    frames,
    options: chartOptions,
}: {
    viz: VizDefinition
    /** Left out, the preview draws sample data and is tagged as a sample. */
    frames?: DataFrame[]
    options: unknown
}): JSX.Element {
    const parsed = viz.optionsSchema.safeParse(chartOptions ?? {})
    if (!parsed.success) {
        return <NoFit />
    }
    const options = parsed.data
    const shown = frames ?? SAMPLE_FRAMES
    const isEmpty = viz.isEmpty ?? hasNoValues
    const Loading = viz.Loading
    return (
        <span className="ChartTypePreview">
            {isEmpty(shown, options) ? (
                <NoFit />
            ) : (
                // Drawn at twice the size and scaled down, so it looks like a tile rather than a cramped chart.
                <span className="ChartTypePreview__canvas">
                    <ErrorBoundary resetKey={shown} tag={PANEL_ERROR_TAG} fallback={<NoFit />}>
                        <Suspense fallback={Loading ? <Loading options={options} /> : null}>
                            <ChartPreviewContext.Provider value>
                                <viz.Component frames={shown} options={options} />
                            </ChartPreviewContext.Provider>
                        </Suspense>
                    </ErrorBoundary>
                </span>
            )}
            {!frames && <Badge className="ChartTypePreview__sample">Sample</Badge>}
        </span>
    )
}
