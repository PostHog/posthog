import type { ComponentProps, ReactElement, ReactNode } from 'react'
import { type StyleProp, StyleSheet, View, type ViewStyle } from 'react-native'
import Animated, { useAnimatedStyle } from 'react-native-reanimated'

import { useMobileLiquidGlass } from '@/lib/featureFlags'

import { GlassBackdrop } from './GlassSurface'
import { OverlayPortal } from './OverlayPortal'
import { useScreenBlurTarget } from './ScreenBlur'
import { Scrim } from './Scrim'
import { createStyles, useTheme } from './theme'
import { motion, radii } from './tokens'
import { useOverlayBack } from './useOverlayBack'
import { usePresence } from './usePresence'

interface FloatingCardProps {
    visible: boolean
    onClose: () => void
    children: ReactNode
    style?: ComponentProps<typeof Animated.View>['style']
    transformOrigin?: string
    accessory?: ReactNode
    surface?: ReactNode
    glass?: boolean
    scrimColor?: string
    initialScale?: number
    accessibilityLabel?: string
    testID?: string
}

export function FloatingCard({
    visible,
    onClose,
    children,
    style,
    transformOrigin = 'top',
    accessory,
    surface,
    glass,
    scrimColor,
    initialScale = 0.92,
    accessibilityLabel,
    testID,
}: FloatingCardProps): ReactElement | null {
    const { colors, shadows } = useTheme()
    const styles = useStyles()
    const glassEnabled = useMobileLiquidGlass()
    const blurTarget = useScreenBlurTarget()
    const radius = StyleSheet.flatten(style as StyleProp<ViewStyle>)?.borderRadius
    const cardSurface =
        surface ??
        ((glass ?? glassEnabled) ? (
            <GlassBackdrop
                radius={typeof radius === 'number' ? radius : radii.floating}
                variant="thick"
                blurTarget={blurTarget}
            />
        ) : null)
    const { mounted, progress } = usePresence(visible, motion.menu, 'emphasized')
    useOverlayBack(visible, onClose)
    const cardStyle = useAnimatedStyle(() => ({
        opacity: progress.value,
        transform: [
            { scale: initialScale + (1 - initialScale) * progress.value },
            { translateY: -6 * (1 - progress.value) },
        ],
    }))
    if (!mounted) {
        return null
    }
    return (
        <OverlayPortal>
            <View style={styles.overlay} testID={testID}>
                <Scrim color={scrimColor ?? colors.scrimLight} progress={progress} onPress={onClose} />
                <Animated.View
                    accessibilityViewIsModal
                    accessibilityLabel={accessibilityLabel}
                    style={[
                        styles.card,
                        !cardSurface && shadows.floatingSheet,
                        { transformOrigin },
                        style,
                        cardSurface ? styles.transparent : null,
                        cardStyle,
                    ]}
                >
                    {cardSurface}
                    {children}
                </Animated.View>
                {accessory}
            </View>
        </OverlayPortal>
    )
}

const useStyles = createStyles(({ colors }) => ({
    overlay: {
        position: 'absolute',
        top: 0,
        right: 0,
        bottom: 0,
        left: 0,
        zIndex: 30,
    },
    transparent: { backgroundColor: 'transparent', borderColor: 'transparent' },
    card: {
        position: 'absolute',
        backgroundColor: colors.surface,
        borderRadius: radii.floating,
    },
}))
