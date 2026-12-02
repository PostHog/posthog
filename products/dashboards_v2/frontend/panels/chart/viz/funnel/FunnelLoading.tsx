import './FunnelLoading.css'

import { Skeleton } from '@posthog/quill'

import { ChartFrameSkeleton } from '../../ChartFrameSkeleton'

const STEP_HEIGHTS = ['full', '3-5', '2-5', '1-4']

export function FunnelLoading(): JSX.Element {
    return (
        <ChartFrameSkeleton>
            {STEP_HEIGHTS.map((height, index) => (
                <Skeleton key={index} className={`FunnelLoading__step FunnelLoading__step--${height}`} />
            ))}
        </ChartFrameSkeleton>
    )
}
