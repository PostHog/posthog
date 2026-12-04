import './ChartFrameSkeleton.css'

import type { ReactNode } from 'react'

import { Skeleton } from '@posthog/quill'

const GRID_LINES = 4

export function ChartFrameSkeleton({ children }: { children: ReactNode }): JSX.Element {
    return (
        <div className="ChartFrameSkeleton" aria-busy="true">
            <div className="ChartFrameSkeleton__plot">
                <div className="ChartFrameSkeleton__yAxis">
                    {Array.from({ length: GRID_LINES }, (_, index) => (
                        <Skeleton key={index} className="ChartFrameSkeleton__yLabel" />
                    ))}
                </div>
                <div className="ChartFrameSkeleton__area">
                    <div className="ChartFrameSkeleton__grid">
                        {Array.from({ length: GRID_LINES }, (_, index) => (
                            <div key={index} className="ChartFrameSkeleton__gridLine" />
                        ))}
                    </div>
                    <div className="ChartFrameSkeleton__content">{children}</div>
                </div>
            </div>
            <div className="ChartFrameSkeleton__xAxis">
                {Array.from({ length: 5 }, (_, index) => (
                    <Skeleton key={index} className="ChartFrameSkeleton__xLabel" />
                ))}
            </div>
        </div>
    )
}

/** A pulsing outline drawn in SVG, for the parts of a chart skeleton that blocks can't draw. */
export function SkeletonSvg({
    viewBox,
    className = 'SkeletonSvg--fill',
    children,
}: {
    viewBox: string
    className?: string
    children: ReactNode
}): JSX.Element {
    return (
        <svg viewBox={viewBox} preserveAspectRatio="none" className={`SkeletonSvg ${className}`} aria-hidden="true">
            {children}
        </svg>
    )
}
