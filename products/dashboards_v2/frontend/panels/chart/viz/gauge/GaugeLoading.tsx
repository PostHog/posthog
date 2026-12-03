import './GaugeLoading.css'

import { SkeletonSvg } from '../../ChartFrameSkeleton'

export function GaugeLoading(): JSX.Element {
    return (
        <div className="GaugeLoading" aria-busy="true">
            <SkeletonSvg viewBox="0 0 100 60" className="GaugeLoading__arc">
                <path
                    d="M10 55 A40 40 0 1 1 90 55"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="8"
                    strokeLinecap="round"
                />
            </SkeletonSvg>
        </div>
    )
}
