import MaskedViewComponent from '@react-native-masked-view/masked-view'
import { BlurView } from 'expo-blur'
import { type ComponentType, type ReactElement, type RefObject, useId } from 'react'
import { Platform, StyleSheet, View, type ViewInstance, type ViewProps, type ViewStyle } from 'react-native'
import Svg, { Defs, LinearGradient, Rect, Stop } from 'react-native-svg'

import { withAlpha } from './glassMaterial'
import { useTheme } from './theme'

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
// Background wash at the clear end of the last layer, and at the edge of the screen. The native blurs add their
// own tint wash, so only the web build draws it.
const WASH_MID = 0.13
const WASH_EDGE = 0.34
// See GlassSurface for how expo-blur intensity relates to a blur in points.
const INTENSITY_PER_POINT = 4.5
const ANDROID_BLUR_REDUCTION = 3

// The upstream declaration extends NativeMethods, which React Native's generated types no longer export.
const MaskedView = MaskedViewComponent as unknown as ComponentType<ViewProps & { maskElement: ReactElement }>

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
            {LAYERS.map((layer) => (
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
    const id = `ramp${useId().replace(/[^a-zA-Z0-9]/g, '')}`
    const up = direction === 'up'
    return (
        <Svg style={styles.fill} width="100%" height="100%" preserveAspectRatio="none">
            <Defs>
                <LinearGradient id={id} x1="0" y1={up ? '0' : '1'} x2="0" y2={up ? '1' : '0'}>
                    <Stop offset={String(start)} stopColor="#000000" stopOpacity={0} />
                    <Stop offset={String(end)} stopColor="#000000" stopOpacity={1} />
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
