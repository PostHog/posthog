import { type ComponentType, type ReactElement, type ReactNode, useState } from 'react'
import {
    Platform,
    Pressable,
    type StyleProp,
    StyleSheet,
    type TextInputProps,
    type TextStyle,
    View,
    type ViewStyle,
} from 'react-native'
import Animated, { FadeIn, useAnimatedStyle } from 'react-native-reanimated'
import { TABS_HEADER_BOTTOM } from '@/features/tabs/TabsHeader'
import { GlassSurface } from '@/ui/GlassSurface'
import { withAlpha } from '@/ui/glassMaterial'
import { ExpandIcon } from '@/ui/icons/ExpandIcon'
import { PaperclipIcon } from '@/ui/icons/PaperclipIcon'
import { PlusIcon } from '@/ui/icons/PlusIcon'
import type { IconProps } from '@/ui/icons/types'
import { Pressable44 } from '@/ui/Pressable44'
import { createStyles, useColors } from '@/ui/theme'
import { iconSizes, motion } from '@/ui/tokens'
import { usePresence } from '@/ui/usePresence'
import { topOffset, useScreenInsets } from '@/ui/useScreenInsets'

const COMPOSE_RADIUS = 27
const PILL_WIDTH = 108
const PILL_HEIGHT = 58
const GUTTER_INSET = 8
const SCRIM_EDGE = 16
const SCRIM = { light: 'rgba(20,18,12,0.22)', dark: 'rgba(0,0,0,0.38)' } as const

/** What the composers draw differently when the Chat pill grows into the floating glass field. */
export interface ComposerField {
    floating: boolean
    typed: boolean
    focused: boolean
    input: Pick<TextInputProps, 'placeholder' | 'onFocus' | 'onBlur' | 'selectionColor' | 'cursorColor'>
    inputStyle?: StyleProp<TextStyle>
    AttachIcon: ComponentType<IconProps>
    attachIconSize: number
    attachIconColor?: string
    attachStyle?: StyleProp<ViewStyle>
}

export function useComposerField(floating: boolean, text: string): ComposerField {
    const colors = useColors()
    const styles = useStyles()
    const [focused, setFocused] = useState(false)
    const typed = text.trim().length > 0
    if (!floating) {
        return {
            floating,
            typed,
            focused: false,
            input: { placeholder: 'Ask anything…' },
            AttachIcon: PaperclipIcon,
            attachIconSize: iconSizes.control,
        }
    }
    return {
        floating,
        typed,
        focused,
        input: {
            placeholder: 'Ask PostHog anything…',
            onFocus: () => setFocused(true),
            onBlur: () => setFocused(false),
            selectionColor: colors.accent,
            cursorColor: colors.accent,
        },
        inputStyle: styles.input,
        AttachIcon: PlusIcon,
        attachIconSize: 22,
        attachIconColor: colors.secondary,
        attachStyle: styles.button,
    }
}

interface ChatComposerChromeProps {
    field: ComposerField
    children: ReactNode
    style: StyleProp<ViewStyle>
    contentStyle?: StyleProp<ViewStyle>
}

export function ChatComposerChrome({ field, children, style, contentStyle }: ChatComposerChromeProps): ReactElement {
    const styles = useStyles()
    const { floating, focused } = field
    const [size, setSize] = useState({ width: 0, height: 0 })
    const { progress } = usePresence(floating && size.width > 0, motion.sheet, 'emphasized')
    // The surface starts as the Chat pill in the bottom-right corner and grows into the full-width field.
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
            style={floating ? styles.card : style}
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
                    {focused ? <View style={styles.focusRing} /> : null}
                    {/* The tab behind the composer is on a separate native screen and cannot be blurred on Android. */}
                    <GlassSurface
                        style={styles.fill}
                        variant="thick"
                        radius={COMPOSE_RADIUS}
                        opaque={Platform.OS === 'android'}
                    />
                    <Animated.View style={[styles.tint, tint]} />
                </Animated.View>
            ) : null}
            <Animated.View style={floating ? [styles.content, reveal] : contentStyle}>{children}</Animated.View>
        </View>
    )
}

interface ComposerRowProps {
    field: ComposerField
    style?: StyleProp<ViewStyle>
    /** The full composer lays the field out in one row with its tools on a short landscape window. */
    compact?: boolean
    leading?: ReactNode
    trailing?: ReactNode
    onExpand?: () => void
    children: ReactNode
}

/**
 * The row around the text field. Its children keep the same positions in both layouts, so the field stays mounted,
 * and keeps its keyboard and draft, when the floating composer opens into the full chat.
 */
export function ComposerInputRow({
    field,
    compact = false,
    leading,
    trailing,
    onExpand,
    children,
}: ComposerRowProps): ReactElement {
    const styles = useStyles()
    const { floating, typed } = field
    const end = typed || !onExpand ? trailing : <ExpandComposerButton onPress={onExpand} />
    return (
        <View style={floating ? styles.row : compact && styles.compactRow}>
            {floating ? leading : null}
            {children}
            {floating ? <View style={styles.slot}>{end}</View> : null}
        </View>
    )
}

/** The tools under the field. The floating field shows them only once there is a draft to send. */
export function ComposerToolbar({
    field,
    style,
    leading,
    trailing,
    onExpand,
    children,
}: ComposerRowProps): ReactElement | null {
    const styles = useStyles()
    if (!field.floating) {
        return (
            <View style={style}>
                {leading}
                {children}
                {trailing}
            </View>
        )
    }
    if (!field.typed) {
        return null
    }
    return (
        <View style={styles.options}>
            {children}
            {onExpand ? <ExpandComposerButton onPress={onExpand} /> : null}
        </View>
    )
}

export function FullComposerOnly({ field, children }: { field: ComposerField; children: ReactNode }): ReactNode {
    return field.floating ? null : children
}

/** Dims the tab's content but leaves its header readable, so the person keeps their place. */
export function GlassComposerBackdrop({ onClose }: { onClose: () => void }): ReactElement {
    const styles = useStyles()
    const top = topOffset(useScreenInsets(), TABS_HEADER_BOTTOM)
    return (
        <Animated.View entering={FadeIn.duration(motion.fade)} style={StyleSheet.absoluteFill} pointerEvents="box-none">
            <View pointerEvents="none" style={[styles.scrimEdge, { top: top - SCRIM_EDGE }]} />
            <Pressable44
                onPress={onClose}
                accessibilityLabel="Dismiss new chat"
                style={[styles.scrim, { top }]}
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
            pressedBackground={colors.pressOverlay}
            style={styles.button}
            testID="chat-composer-expand"
        >
            <ExpandIcon size={iconSizes.control} color={colors.secondary} />
        </Pressable44>
    )
}

const useStyles = createStyles(({ colors, scheme }) => ({
    fill: { flex: 1 },
    card: { marginHorizontal: 12, marginBottom: 10 },
    content: { paddingHorizontal: 6, paddingVertical: 5 },
    material: { position: 'absolute' },
    tint: {
        ...StyleSheet.absoluteFill,
        borderRadius: COMPOSE_RADIUS,
        backgroundColor: colors.accent,
    },
    focusRing: {
        ...StyleSheet.absoluteFill,
        borderRadius: COMPOSE_RADIUS,
        boxShadow: `0px 0px 0px 1.5px ${withAlpha(colors.accent, 0.6)}, 0px 0px 18px -2px ${withAlpha(colors.accent, 0.45)}`,
    },
    row: { flexDirection: 'row', alignItems: 'flex-end', gap: 4 },
    compactRow: { flex: 1, minWidth: 100 },
    slot: { height: 44, justifyContent: 'center' },
    input: { flex: 1, minWidth: 0, minHeight: 44, paddingHorizontal: 0, paddingVertical: 11 },
    options: { flexDirection: 'row', alignItems: 'center', gap: 6, paddingLeft: 4 },
    scrim: { position: 'absolute', left: 0, right: 0, bottom: 0, backgroundColor: SCRIM[scheme] },
    scrimEdge: {
        position: 'absolute',
        left: 0,
        right: 0,
        height: SCRIM_EDGE,
        backgroundImage: `linear-gradient(to bottom, transparent, ${SCRIM[scheme]})`,
    },
    button: {
        width: 40,
        height: 44,
        borderRadius: 20,
        alignItems: 'center',
        justifyContent: 'center',
    },
}))
