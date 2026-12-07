import { BlurView } from 'expo-blur'
import { GlassContainer, GlassView, isGlassEffectAPIAvailable, isLiquidGlassAvailable } from 'expo-glass-effect'
import type { ReactElement, ReactNode, RefObject } from 'react'
import { Platform, type StyleProp, StyleSheet, View, type ViewInstance, type ViewStyle } from 'react-native'

import { useScreenBlurTarget } from './ScreenBlur'
import { type Theme, useTheme } from './theme'

type GlassVariant = 'regular' | 'accent' | 'selection' | 'thick' | 'clear'

interface GlassSurfaceProps {
    children?: ReactNode
    style?: StyleProp<ViewStyle>
    radius: number
    variant?: GlassVariant
    interactive?: boolean
    blurTarget?: RefObject<ViewInstance | null>
}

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

function fallbackFill(variant: GlassVariant, { colors, scheme }: Theme, canBlur: boolean): string {
    switch (variant) {
        case 'accent':
            return `${colors.accent}${canBlur ? 'D1' : 'F0'}`
        case 'selection':
            return `${colors.accent}4D`
        case 'clear':
            return canBlur ? 'rgba(0,0,0,0.30)' : 'rgba(0,0,0,0.64)'
        case 'thick':
            return `${colors.surface}${canBlur ? 'C2' : 'F5'}`
        default:
            return `${colors.surface}${canBlur ? (scheme === 'dark' ? '6B' : '38') : 'E6'}`
    }
}

export function GlassSurface({
    children,
    style,
    radius,
    variant = 'regular',
    interactive = false,
    blurTarget,
}: GlassSurfaceProps): ReactElement {
    const theme = useTheme()
    const screenTarget = useScreenBlurTarget()
    const corners = { borderRadius: radius, borderCurve: 'continuous' } as const

    const isSelection = variant === 'selection'

    // Native glass that sits inside the bar's own glass renders as a soft glow that spreads past the slot,
    // so the selected slot always uses the drawn fill and rim.
    if (supportsNativeGlass() && !isSelection) {
        return (
            <GlassView
                style={[corners, style]}
                colorScheme={theme.scheme}
                glassEffectStyle={variant === 'clear' ? 'clear' : 'regular'}
                tintColor={nativeTint(variant, theme)}
                isInteractive={interactive}
            >
                {children}
            </GlassView>
        )
    }

    const target = Platform.OS === 'android' ? (blurTarget ?? screenTarget) : undefined
    const canBlur = Platform.OS !== 'android' || (target !== undefined && Number(Platform.Version) >= 31)
    const dark = theme.scheme === 'dark' || variant === 'clear'
    const shade = isSelection ? undefined : Platform.OS === 'android' ? styles.androidShade : theme.shadows.floatingBar
    const rim = isSelection
        ? { borderColor: `${theme.colors.accent}80` }
        : {
              borderColor: dark ? '#FFFFFF30' : '#FFFFFFB3',
              borderTopColor: dark ? '#FFFFFF59' : '#FFFFFF',
              borderBottomColor: dark ? '#00000052' : '#1F1F1C26',
          }

    return (
        <View style={[corners, shade, style]}>
            <View pointerEvents="none" style={[styles.backdrop, corners]}>
                {canBlur && !isSelection ? (
                    <BlurView
                        style={StyleSheet.absoluteFill}
                        tint={dark ? 'dark' : 'light'}
                        intensity={variant === 'thick' ? 56 : 28}
                        blurMethod="dimezisBlurViewSdk31Plus"
                        blurTarget={target}
                    />
                ) : null}
                <View
                    style={[
                        StyleSheet.absoluteFill,
                        corners,
                        styles.rim,
                        rim,
                        { backgroundColor: fallbackFill(variant, theme, canBlur) },
                    ]}
                />
            </View>
            {children}
        </View>
    )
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
    rim: { borderWidth: 1 },
    // Android draws an elevation shadow under the whole view, and a translucent fill shows it as a gray smudge.
    // A box shadow draws only outside the surface.
    androidShade: { boxShadow: '0px 8px 24px rgba(0,0,0,0.12)' },
})
