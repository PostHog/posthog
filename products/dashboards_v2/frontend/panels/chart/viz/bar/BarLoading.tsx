import './BarLoading.css'

import { Skeleton } from '@posthog/quill'

import { ChartFrameSkeleton } from '../../ChartFrameSkeleton'

// Fixed heights, so every load draws the same outline and a story renders the same picture on each run.
const BAR_HEIGHTS = ['1-3', '1-2', '2-5', '3-5', '1-2', '3-4', '3-5', '4-5', '2-3', '5-6']

export function BarLoading(): JSX.Element {
    return (
        <ChartFrameSkeleton>
            {BAR_HEIGHTS.map((height, index) => (
                <Skeleton key={index} className={`BarLoading__bar BarLoading__bar--${height}`} />
            ))}
        </ChartFrameSkeleton>
    )
}
