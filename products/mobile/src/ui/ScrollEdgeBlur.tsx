import { BlurView } from 'expo-blur'
import type { ReactElement, RefObject } from 'react'
import { Platform, StyleSheet, View, type ViewInstance, type ViewStyle } from 'react-native'

import { MaskedView } from './FadeMask'
import { withAlpha } from './glassMaterial'
import { useTheme } from './theme'
import { VerticalGradient } from './VerticalGradient'

interface ScrollEdgeBlurProps {
    /** `up`: strongest at the bottom, for content under a bottom bar. `down`: strongest at the top. */
    direction: 'up' | 'down'
    blurTarget?: RefObject<ViewInstance | null>
}

// Stacked blurs that each fade in further along the band, so the blur ramps up instead of crossfading between
// sharp and blurred text. Offsets run from the clear end of the band to the edge of the screen.
const LAYERS = [
    { key: 'faint', blur: 1, start: 0, end: 0.28 },
    { key: 'light', blur: 2.5, start: 0.3, end: 0.62 },
    { key: 'medium', blur: 4, start: 0.62, end: 0.88 },
    { key: 'strong', blur: 6, start: 0.8, end: 1 },
] as const
// Each Android BlurView redraws the scrolling target. Feather one pass to keep scroll rendering responsive.
const ANDROID_LAYERS = [{ key: 'android', blur: 6, start: 0, end: 0.55 }] as const

// Background wash at the clear end of the last layer, and at the edge of the screen. The native blurs add their
// own tint wash, so only the web build draws it.
const WASH_MID = 0.13
const WASH_EDGE = 0.34
// See GlassSurface for how expo-blur intensity relates to a blur in points.
const INTENSITY_PER_POINT = 4.5
const ANDROID_BLUR_REDUCTION = 3

export function ScrollEdgeBlur({ direction, blurTarget }: ScrollEdgeBlurProps): ReactElement {
    const { colors, scheme } = useTheme()
    const toEdge = direction === 'up' ? 'bottom' : 'top'
    if (Platform.OS === 'web') {
        const wash = `linear-gradient(to ${toEdge}, ${withAlpha(colors.background, 0)} 0%, ${withAlpha(
            colors.background,
            WASH_MID
        )} 80%, ${withAlpha(colors.background, WASH_EDGE)} 100%)`
        return (
            <View pointerEvents="none" style={styles.fill}>
                {LAYERS.map((layer) => (
                    <View key={layer.key} style={[styles.fill, webLayer(layer.blur, layer.start, layer.end, toEdge)]} />
                ))}
                <View style={[styles.fill, { backgroundImage: wash }]} />
            </View>
        )
    }
    return (
        <View pointerEvents="none" style={styles.fill}>
            {(Platform.OS === 'android' ? ANDROID_LAYERS : LAYERS).map((layer) => (
                <MaskedView
                    key={layer.key}
                    style={styles.fill}
                    maskElement={<RampMask start={layer.start} end={layer.end} direction={direction} />}
                >
                    <BlurView
                        style={styles.fill}
                        intensity={Math.round(layer.blur * INTENSITY_PER_POINT)}
                        tint={scheme}
                        blurReductionFactor={ANDROID_BLUR_REDUCTION}
                        blurMethod="dimezisBlurView"
                        blurTarget={Platform.OS === 'android' ? blurTarget : undefined}
                    />
                </MaskedView>
            ))}
        </View>
    )
}

function webLayer(blur: number, start: number, end: number, toEdge: 'top' | 'bottom'): ViewStyle {
    const filter = `blur(${blur}px)`
    const mask = `linear-gradient(to ${toEdge}, transparent ${start * 100}%, #000 ${end * 100}%)`
    return {
        backdropFilter: filter,
        WebkitBackdropFilter: filter,
        maskImage: mask,
        WebkitMaskImage: mask,
    } as unknown as ViewStyle
}

// Only the alpha of a mask element matters: clear before `start`, opaque from `end` to the edge of the screen.
function RampMask({ start, end, direction }: { start: number; end: number; direction: 'up' | 'down' }): ReactElement {
    const stops = [
        { key: 'clear', offset: start, color: '#000000', opacity: 0 },
        { key: 'solid', offset: end, color: '#000000', opacity: 1 },
    ]
    return <VerticalGradient from={direction === 'up' ? 'top' : 'bottom'} stops={stops} />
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
