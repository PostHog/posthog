import './ChartSampleData.css'

import { type ComponentType, Suspense } from 'react'

import { Badge, Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import { SAMPLE_FRAMES } from './data/sampleFrames'
import type { VizDefinition } from './vizTypes'

/**
 * A kind of chart drawn from made-up frames and marked as sample data. It is faded and ignores the pointer, because its
 * numbers are invented and nothing may read them back out.
 */
export function ChartSampleData<Options>({
    viz,
    options,
    Loading,
}: {
    viz: VizDefinition<Options>
    options: Options
    Loading: ComponentType<{ options: Options }>
}): JSX.Element {
    return (
        <div className="ChartSampleData" data-attr="dashboard-v2-sample-data">
            <Tooltip>
                <TooltipTrigger render={<Badge className="ChartSampleData__badge" tabIndex={0} />}>
                    Sample data
                </TooltipTrigger>
                <TooltipContent className="ChartSampleData__tooltip">
                    This chart shows made-up data. Your real data shows here once it starts coming in.
                </TooltipContent>
            </Tooltip>
            <div className="ChartSampleData__faded" aria-hidden="true">
                <Suspense fallback={<Loading options={options} />}>
                    <viz.Component frames={viz.sampleFrames ?? SAMPLE_FRAMES} options={options} />
                </Suspense>
            </div>
        </div>
    )
}
