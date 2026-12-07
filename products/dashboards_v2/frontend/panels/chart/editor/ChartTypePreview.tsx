import './ChartTypePreview.css'

import { type ReactNode, Suspense, useMemo } from 'react'

import { Badge } from '@posthog/quill'

import type { DataFrame } from '../../../query/queryTypes'
import { ErrorBoundary } from '../../core/ErrorBoundary'
import { keptOptions } from '../chartOptionFields'
import { ChartPreviewContext } from '../chartPreviewContext'
import { SAMPLE_FRAMES } from '../data/sampleFrames'
import type { VizDefinition, VizOptions } from '../vizTypes'
import { drawableFrames } from './drawableFrames'

// pinned: error tracking tag. A preview that fails falls back to sample data, so it is told apart from a crashed tile.
const PREVIEW_ERROR_TAG = 'dashboards-v2-chart-preview'

function NoPreview(): JSX.Element {
    return <span className="ChartTypePreview__message">No preview</span>
}

function Drawing({
    viz,
    frames,
    options,
    fallback,
    children,
}: {
    viz: VizDefinition
    frames: DataFrame[]
    options: unknown
    fallback: ReactNode
    children?: ReactNode
}): JSX.Element {
    const Loading = viz.Loading
    return (
        <ErrorBoundary resetKey={frames} tag={PREVIEW_ERROR_TAG} fallback={fallback}>
            {/* Drawn at twice the size and scaled down, so it looks like a tile rather than a cramped chart. */}
            <span className="ChartTypePreview__canvas">
                <Suspense fallback={Loading ? <Loading options={options} /> : null}>
                    <ChartPreviewContext.Provider value>
                        <viz.Component frames={frames} options={options} />
                    </ChartPreviewContext.Provider>
                </Suspense>
            </span>
            {children}
        </ErrorBoundary>
    )
}

export function ChartTypePreview({
    viz,
    frames,
    options: chartOptions,
    current,
}: {
    viz: VizDefinition
    /** The preview draws sample data, tagged as a sample, when there are none or this kind cannot draw them. */
    frames: DataFrame[] | undefined
    options: unknown
    /** Whether the chart being edited is this kind. Another kind is drawn with the options it would keep. */
    current: boolean
}): JSX.Element {
    // Parsed once per change, so the chart keeps its config between renders.
    const parsed = useMemo(
        () =>
            viz.optionsSchema.safeParse(
                current ? (chartOptions ?? {}) : keptOptions((chartOptions ?? {}) as VizOptions, viz)
            ),
        [viz, chartOptions, current]
    )
    if (!parsed.success) {
        return (
            <span className="ChartTypePreview">
                <NoPreview />
            </span>
        )
    }
    const options = parsed.data
    const drawable = drawableFrames(viz, frames, options)
    const sample = (
        <Drawing viz={viz} frames={viz.sampleFrames ?? SAMPLE_FRAMES} options={options} fallback={<NoPreview />}>
            <Badge className="ChartTypePreview__sample">Sample</Badge>
        </Drawing>
    )
    return (
        <span className="ChartTypePreview">
            {drawable ? <Drawing viz={viz} frames={drawable} options={options} fallback={sample} /> : sample}
        </span>
    )
}
