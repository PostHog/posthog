import { BlurView } from 'expo-blur'
import { GlassContainer, GlassView, isGlassEffectAPIAvailable, isLiquidGlassAvailable } from 'expo-glass-effect'
import { type ReactElement, type ReactNode, type RefObject, useId, useState } from 'react'
import {
    type LayoutChangeEvent,
    Platform,
    type StyleProp,
    StyleSheet,
    View,
    type ViewInstance,
    type ViewStyle,
} from 'react-native'
import Svg, { Defs, LinearGradient, Rect, Stop } from 'react-native-svg'

import {
    blurTintWash,
    fillOverWash,
    type GlassMaterial,
    type GlassVariant,
    glassMaterial,
    withAlpha,
} from './glassMaterial'
import { useGlassBlurTarget } from './ScreenBlur'
import { type Theme, useTheme } from './theme'

interface GlassSurfaceProps {
    children?: ReactNode
    style?: StyleProp<ViewStyle>
    radius: number
    variant?: GlassVariant
    interactive?: boolean
    opaque?: boolean
    blurTarget?: RefObject<ViewInstance | null>
}

export const glassPressStyle = { opacity: 0.8 }

type GlassBackdropProps = Pick<GlassSurfaceProps, 'radius' | 'variant' | 'opaque' | 'blurTarget'>

export function GlassBackdrop(props: GlassBackdropProps): ReactElement {
    return (
        <View
            pointerEvents="none"
            accessibilityElementsHidden
            importantForAccessibility="no-hide-descendants"
            style={StyleSheet.absoluteFill}
        >
            <GlassSurface {...props} style={StyleSheet.absoluteFill} />
        </View>
    )
}

const RIM_WIDTH = 1.25
// expo-blur maps intensity to a blur radius per platform. These factors bring both close to the material's
// Gaussian blur: iOS reaches it at about 4.5 intensity per point, and Android divides intensity by the reduction
// factor to get a radius that is about 1.5 times the Gaussian sigma.
const INTENSITY_PER_POINT = 4.5
const ANDROID_BLUR_REDUCTION = 3

function supportsNativeGlass(): boolean {
    return Platform.OS === 'ios' && isGlassEffectAPIAvailable() && isLiquidGlassAvailable()
}

function nativeTint(variant: GlassVariant, { colors }: Theme): string | undefined {
    switch (variant) {
        case 'accent':
            return colors.accent
        case 'thick':
            return `${colors.surface}B8`
    }
}

export function GlassSurface({
    children,
    style,
    radius,
    variant = 'regular',
    interactive = false,
    opaque = false,
    blurTarget,
}: GlassSurfaceProps): ReactElement {
    const theme = useTheme()
    const glassBlurTarget = useGlassBlurTarget(blurTarget)
    const android = Platform.OS === 'android'
    const material = glassMaterial(variant, theme, android)
    const corners = { borderRadius: radius, borderCurve: 'continuous' } as const
    const shade = { boxShadow: material.shadow }

    // Native glass that sits inside the bar's own glass renders as a soft glow that spreads past the slot,
    // so the selected slot always uses the drawn material.
    if (!opaque && supportsNativeGlass() && variant !== 'selection') {
        // The system draws the fill, blur and refraction. Over flat backgrounds that alone reads as a flat pill,
        // so the drawn sheen, edges and rim go on top.
        return (
            <GlassView
                style={[corners, shade, style]}
                colorScheme={variant === 'clear' ? 'dark' : theme.scheme}
                glassEffectStyle={variant === 'clear' ? 'clear' : 'regular'}
                tintColor={nativeTint(variant, theme)}
                isInteractive={interactive}
            >
                <View
                    pointerEvents="none"
                    style={[StyleSheet.absoluteFill, corners, { backgroundImage: material.sheen }]}
                />
                <GlassLight material={material} radius={radius} />
                {children}
            </GlassView>
        )
    }

    const scheme = variant === 'clear' ? 'dark' : theme.scheme
    const target = android ? glassBlurTarget : undefined
    const canBlur =
        !opaque && material.blur > 0 && (!android || (target !== undefined && Number(Platform.Version) >= 31))
    const intensity = Math.round(material.blur * INTENSITY_PER_POINT)
    let backdrop: ReactElement | null = null
    let fill = material.blur > 0 && !canBlur ? material.solidFill : material.fill
    if (opaque) {
        fill = withAlpha(material.solidFill, 1)
    }
    if (canBlur && Platform.OS === 'web') {
        backdrop = <View style={[StyleSheet.absoluteFill, webBackdrop(material)]} />
    } else if (canBlur) {
        backdrop = (
            <BlurView
                style={StyleSheet.absoluteFill}
                tint={scheme}
                intensity={intensity}
                blurReductionFactor={ANDROID_BLUR_REDUCTION}
                blurMethod="dimezisBlurViewSdk31Plus"
                blurTarget={target}
            />
        )
        fill = fillOverWash(material.fill, blurTintWash(intensity, scheme))
    }

    return (
        <View style={[corners, shade, style]}>
            <View pointerEvents="none" style={[styles.backdrop, corners]}>
                {backdrop}
                <View style={[StyleSheet.absoluteFill, { backgroundColor: fill, backgroundImage: material.sheen }]} />
            </View>
            <GlassLight material={material} radius={radius} />
            {children}
        </View>
    )
}

// The web build blurs with CSS, which can also saturate and brighten the backdrop like the native material.
function webBackdrop({ blur, saturate, brightness }: GlassMaterial): ViewStyle {
    const filter = `blur(${blur}px) saturate(${saturate}) brightness(${brightness})`
    return { backdropFilter: filter, WebkitBackdropFilter: filter } as unknown as ViewStyle
}

interface Size {
    width: number
    height: number
}

// Edges and glow are inset shadows. The specular rim is a gradient stroke, which needs the surface size.
function GlassLight({ material, radius }: { material: GlassMaterial; radius: number }): ReactElement {
    const [size, setSize] = useState<Size | null>(null)
    const id = `rim${useId().replace(/[^a-zA-Z0-9]/g, '')}`
    const { rim } = material
    const onLayout = rim
        ? ({ nativeEvent: { layout } }: LayoutChangeEvent) => {
              if (layout.width !== size?.width || layout.height !== size?.height) {
                  setSize({ width: layout.width, height: layout.height })
              }
          }
        : undefined
    return (
        <View
            pointerEvents="none"
            onLayout={onLayout}
            style={[styles.light, { borderRadius: radius, borderCurve: 'continuous', boxShadow: material.edges }]}
        >
            {rim && size && size.width > 0 && size.height > 0 ? (
                <Svg style={StyleSheet.absoluteFill} width={size.width} height={size.height}>
                    <Defs>
                        <LinearGradient id={id} gradientUnits="userSpaceOnUse" {...cssAngleLine(135, size)}>
                            <Stop offset="0" stopColor="#FFFFFF" stopOpacity={rim.start} />
                            <Stop offset="0.3" stopColor="#FFFFFF" stopOpacity={0} />
                            <Stop offset="0.6" stopColor="#FFFFFF" stopOpacity={0} />
                            <Stop offset="1" stopColor="#FFFFFF" stopOpacity={rim.end} />
                        </LinearGradient>
                    </Defs>
                    <Rect
                        x={RIM_WIDTH / 2}
                        y={RIM_WIDTH / 2}
                        width={size.width - RIM_WIDTH}
                        height={size.height - RIM_WIDTH}
                        rx={Math.max(0, Math.min(radius, size.width / 2, size.height / 2) - RIM_WIDTH / 2)}
                        fill="none"
                        stroke={`url(#${id})`}
                        strokeWidth={RIM_WIDTH}
                    />
                </Svg>
            ) : null}
        </View>
    )
}

// The gradient line of a CSS `linear-gradient(<angle>)`: through the center, long enough that its ends touch
// the corners, so the rim falls on the same corners as on the web.
function cssAngleLine(degrees: number, { width, height }: Size): { x1: number; y1: number; x2: number; y2: number } {
    const radians = (degrees * Math.PI) / 180
    const dx = Math.sin(radians)
    const dy = -Math.cos(radians)
    const half = (Math.abs(width * dx) + Math.abs(height * dy)) / 2
    return {
        x1: width / 2 - dx * half,
        y1: height / 2 - dy * half,
        x2: width / 2 + dx * half,
        y2: height / 2 + dy * half,
    }
}

interface GlassGroupProps {
    children: ReactNode
    style?: StyleProp<ViewStyle>
    spacing?: number
}

export function GlassGroup({ children, style, spacing = 8 }: GlassGroupProps): ReactElement {
    if (supportsNativeGlass()) {
        return (
            <GlassContainer style={style} spacing={spacing} pointerEvents="box-none">
                {children}
            </GlassContainer>
        )
    }
    return (
        <View style={style} pointerEvents="box-none">
            {children}
        </View>
    )
}

const styles = StyleSheet.create({
    backdrop: { ...StyleSheet.absoluteFill, overflow: 'hidden' },
    // Clipped so the rim follows the continuous corner curve on iOS.
    light: { ...StyleSheet.absoluteFill, overflow: 'hidden' },
})
