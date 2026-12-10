import type { ReactElement } from 'react'

import { type FadeCurve, fadeStops } from './fadeStops'
import { useColors } from './theme'
import { VerticalGradient } from './VerticalGradient'

interface FadeEdgeProps {
    /** `down`: solid at the top, clear at the bottom. `up`: solid at the bottom, clear at the top. */
    direction: 'down' | 'up'
    solid: number
    curve?: FadeCurve
    color?: string
    /** Opacity of the solid part. Below 1 the content behind shows through, for use over a blur. */
    opacity?: number
}

export function FadeEdge({
    direction,
    solid,
    curve = 'linear',
    color: colorProp,
    opacity = 1,
}: FadeEdgeProps): ReactElement {
    const colors = useColors()
    const color = colorProp ?? colors.background
    const stops = fadeStops(solid, curve).map((stop) => ({ ...stop, color, opacity: opacity * stop.opacity }))
    return <VerticalGradient from={direction === 'down' ? 'top' : 'bottom'} stops={stops} />
}
