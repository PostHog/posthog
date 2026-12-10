import { type ReactElement, useId } from 'react'
import { StyleSheet } from 'react-native'
import Svg, { Defs, LinearGradient, Rect, Stop } from 'react-native-svg'

export interface GradientStop {
    key: string
    offset: number
    color: string
    opacity: number
}

interface VerticalGradientProps {
    /** The edge where offset 0 sits. */
    from: 'top' | 'bottom'
    stops: readonly GradientStop[]
}

// Drawn with SVG so no gradient dependency is needed. It fills its parent and never takes touches.
export function VerticalGradient({ from, stops }: VerticalGradientProps): ReactElement {
    const id = `gradient${useId().replace(/[^a-zA-Z0-9]/g, '')}`
    const top = from === 'top'
    return (
        <Svg style={styles.fill} width="100%" height="100%" preserveAspectRatio="none">
            <Defs>
                <LinearGradient id={id} x1="0" y1={top ? '0' : '1'} x2="0" y2={top ? '1' : '0'}>
                    {stops.map((stop) => (
                        <Stop
                            key={stop.key}
                            offset={String(stop.offset)}
                            stopColor={stop.color}
                            stopOpacity={stop.opacity}
                        />
                    ))}
                </LinearGradient>
            </Defs>
            <Rect x="0" y="0" width="100%" height="100%" fill={`url(#${id})`} />
        </Svg>
    )
}

const styles = StyleSheet.create({
    fill: {
        position: 'absolute',
        top: 0,
        right: 0,
        bottom: 0,
        left: 0,
        pointerEvents: 'none',
    },
})
