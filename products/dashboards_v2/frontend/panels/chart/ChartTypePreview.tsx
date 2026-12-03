import './ChartTypePreview.css'

import { Suspense } from 'react'

import { ErrorBoundary, PANEL_ERROR_TAG } from '../core/ErrorBoundary'
import { type ContentPanel } from '../core/panelSchema'
import { hasNoValues, shownFramesOf } from './ChartPanel'
import type { ChartConfig } from './chartSpec'
import { SAMPLE_FRAMES } from './data/sampleFrames'
import type { VizDefinition } from './vizTypes'

function NoFit(): JSX.Element {
    return <span className="ChartTypePreview__message">Can't show this data</span>
}

/** A small, still picture of `panel`'s data drawn as `viz`, or of sample data while the panel has none. */
export function ChartTypePreview({
    viz,
    panel,
}: {
    viz: VizDefinition
    panel: ContentPanel<ChartConfig>
}): JSX.Element {
    const frames = shownFramesOf(panel) ?? SAMPLE_FRAMES
    const current = viz.type === panel.config.viz.type
    const parsed = viz.optionsSchema.safeParse(current ? (panel.config.viz.options ?? {}) : {})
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
                            <viz.Component frames={frames} options={options} />
                        </Suspense>
                    </ErrorBoundary>
                </span>
            )}
        </span>
    )
}
