import { type ReactElement, type ReactNode, useState } from 'react'
import { Pressable, type StyleProp, StyleSheet, View, type ViewStyle } from 'react-native'
import Animated, { FadeIn, useAnimatedStyle } from 'react-native-reanimated'
import { GlassSurface } from '@/ui/GlassSurface'
import { ExpandIcon } from '@/ui/icons/ExpandIcon'
import { Pressable44 } from '@/ui/Pressable44'
import { createStyles, useColors } from '@/ui/theme'
import { iconSizes, motion } from '@/ui/tokens'
import { usePresence } from '@/ui/usePresence'

const COMPOSE_RADIUS = 29
const PILL_WIDTH = 108
const PILL_HEIGHT = 58
const GUTTER_INSET = 8

interface ChatComposerChromeProps {
    children: ReactNode
    style: StyleProp<ViewStyle>
    contentStyle?: StyleProp<ViewStyle>
    floating: boolean
    focused: boolean
}

export function ChatComposerChrome({
    children,
    style,
    contentStyle,
    floating,
    focused,
}: ChatComposerChromeProps): ReactElement {
    const styles = useStyles()
    const [size, setSize] = useState({ width: 0, height: 0 })
    const { progress } = usePresence(floating && size.width > 0, motion.sheet, 'emphasized')
    const surface = useAnimatedStyle(() => {
        const remaining = 1 - progress.value
        return {
            left: Math.max(0, size.width - PILL_WIDTH - GUTTER_INSET) * remaining,
            right: GUTTER_INSET * remaining,
            top: Math.max(0, size.height - PILL_HEIGHT) * remaining,
            bottom: 0,
        }
    })
    const reveal = useAnimatedStyle(() => ({ opacity: progress.value }))
    const tint = useAnimatedStyle(() => ({ opacity: 0.55 * (1 - progress.value) }))

    return (
        <View
            style={style}
            onLayout={
                floating
                    ? ({ nativeEvent: { layout: next } }) =>
                          setSize((previous) =>
                              previous.width === next.width && previous.height === next.height
                                  ? previous
                                  : { width: next.width, height: next.height }
                          )
                    : undefined
            }
        >
            {floating && size.width > 0 ? (
                <Animated.View style={[styles.material, surface]} pointerEvents="none">
                    <GlassSurface style={styles.fill} variant="thick" radius={COMPOSE_RADIUS} />
                    <Animated.View style={[styles.tint, tint]} />
                    {focused ? <View style={styles.focusRing} /> : null}
                </Animated.View>
            ) : null}
            <Animated.View style={[contentStyle, floating && reveal]}>{children}</Animated.View>
        </View>
    )
}

export function GlassComposerBackdrop({ onClose }: { onClose: () => void }): ReactElement {
    const styles = useStyles()
    return (
        <Animated.View entering={FadeIn.duration(motion.fade)} style={StyleSheet.absoluteFill}>
            <Pressable44
                onPress={onClose}
                accessibilityLabel="Dismiss new chat"
                style={styles.scrim}
                hitSlop={0}
                testID="chat-composer-dismiss"
            />
        </Animated.View>
    )
}

/**
 * Fills the space above the floating composer. Android's blur target view takes touches even with
 * `pointerEvents="box-none"`, so the backdrop below it never gets the press. This area closes the composer instead.
 */
export function GlassComposerDismissArea({ onClose }: { onClose: () => void }): ReactElement {
    const styles = useStyles()
    return <Pressable onPress={onClose} accessible={false} importantForAccessibility="no" style={styles.fill} />
}

export function ExpandComposerButton({ onPress }: { onPress: () => void }): ReactElement {
    const colors = useColors()
    const styles = useStyles()
    return (
        <Pressable44
            onPress={onPress}
            accessibilityLabel="Open full chat"
            pressedBackground={colors.pressed}
            style={styles.expand}
            testID="chat-composer-expand"
        >
            <ExpandIcon size={iconSizes.control} color={colors.secondary} />
        </Pressable44>
    )
}

const useStyles = createStyles(({ colors, scheme }) => ({
    fill: { flex: 1 },
    material: { position: 'absolute' },
    tint: {
        ...StyleSheet.absoluteFill,
        borderRadius: COMPOSE_RADIUS,
        backgroundColor: colors.accent,
    },
    focusRing: {
        ...StyleSheet.absoluteFill,
        borderWidth: 1.5,
        borderRadius: COMPOSE_RADIUS,
        borderColor: colors.accent,
    },
    scrim: {
        flex: 1,
        backgroundColor: scheme === 'dark' ? 'rgba(0,0,0,0.34)' : 'rgba(31,31,28,0.22)',
    },
    expand: {
        width: 40,
        height: 40,
        borderRadius: 20,
        alignItems: 'center',
        justifyContent: 'center',
    },
}))
