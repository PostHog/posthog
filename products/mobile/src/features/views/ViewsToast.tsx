import { type ComponentType, type ReactElement, useCallback, useContext, useEffect, useRef, useState } from 'react'
import { AccessibilityInfo, Platform, Text, View } from 'react-native'
import Animated, { FadeIn, FadeOut } from 'react-native-reanimated'
import { NavToastsContext } from '@/features/tabs/navToasts'
import { useMobileLiquidGlass } from '@/lib/featureFlags'
import { GlassSurface } from '@/ui/GlassSurface'
import type { IconProps } from '@/ui/icons/types'
import { OverlayPortal } from '@/ui/OverlayPortal'
import { Pressable44 } from '@/ui/Pressable44'
import { useScreenBlurTarget } from '@/ui/ScreenBlur'
import { createStyles, useTheme } from '@/ui/theme'
import { radii } from '@/ui/tokens'
import { useAppLayout } from '@/ui/useAppLayout'
import { useOverlayPane } from '@/ui/useOverlayPane'
import { bottomOffset, tabBottomOffset, useScreenInsets } from '@/ui/useScreenInsets'

const SHOW_MS = 2600
/** Long enough to reach Undo after reading the message. */
const SHOW_WITH_UNDO_MS = 4500

export interface ToastMessage {
    id: number
    text: string
    undo?: () => void
    Icon?: ComponentType<IconProps>
}

export interface Toasts {
    toast: ToastMessage | null
    show: (text: string, undo?: () => void, Icon?: ComponentType<IconProps>) => void
    hide: () => void
}

/** One toast at a time: a new message replaces the old one. */
export function useToasts(): Toasts {
    const [toast, setToast] = useState<ToastMessage | null>(null)
    const counter = useRef(0)
    const show = useCallback((text: string, undo?: () => void, Icon?: ComponentType<IconProps>) => {
        counter.current += 1
        setToast({ id: counter.current, text, undo, Icon })
        AccessibilityInfo.announceForAccessibility(text)
    }, [])
    const hide = useCallback(() => setToast(null), [])
    useEffect(() => {
        if (!toast) {
            return undefined
        }
        const timer = setTimeout(() => setToast(null), toast.undo ? SHOW_WITH_UNDO_MS : SHOW_MS)
        return () => clearTimeout(timer)
    }, [toast])
    return { toast, show, hide }
}

interface ViewsToastProps {
    toast: ToastMessage | null
    onHide: () => void
    /** Design-frame distance from the bottom edge: above the bottom bar on a tab, lower on a pushed screen. */
    bottom?: number
}

/**
 * A confirmation that can undo an action. It draws through the nearest `OverlayHost`, so a toast from
 * a view's header still sits at the bottom of the screen, above the tab bar and any open sheet.
 */
export function ViewsToast({ toast, onHide, bottom }: ViewsToastProps): ReactElement | null {
    const { colors, shadows } = useTheme()
    const styles = useStyles()
    const insets = useScreenInsets()
    const pane = useOverlayPane()
    const { rail } = useAppLayout()
    const tabToasts = useContext(NavToastsContext)
    const blurTarget = useScreenBlurTarget()
    const glass = useMobileLiquidGlass()
    if (!toast) {
        return null
    }
    const { Icon, undo } = toast
    const aboveBar = glass && tabToasts !== null && !rail && bottom === undefined
    const bottomPosition = aboveBar
        ? tabBottomOffset(insets)
        : bottomOffset(insets, bottom ?? (Platform.OS === 'ios' ? 50 : 114))
    const contents = (
        <>
            {glass && Icon ? (
                <View style={styles.icon} accessibilityElementsHidden importantForAccessibility="no-hide-descendants">
                    <Icon size={18} color={colors.ink} />
                </View>
            ) : null}
            <Text style={[styles.text, glass && styles.glassText, glass && !!undo && styles.actionText]}>
                {toast.text}
            </Text>
            {undo ? (
                <Pressable44
                    onPress={() => {
                        onHide()
                        undo()
                    }}
                    accessibilityLabel="Undo"
                    pressedBackground={glass ? colors.pressed : colors.inkHover}
                    style={[styles.undo, glass && styles.glassUndo]}
                    testID="views-toast-undo"
                >
                    <Text style={[styles.undoText, glass && styles.glassUndoText]}>Undo</Text>
                </Pressable44>
            ) : null}
        </>
    )
    const contentStyle = [styles.toast, !undo && styles.solo, glass && !!Icon && styles.withIcon]
    return (
        <OverlayPortal>
            <View
                pointerEvents="box-none"
                style={{ position: 'absolute', left: pane.x, top: pane.y, width: pane.width, height: pane.height }}
            >
                <Animated.View
                    key={toast.id}
                    entering={FadeIn.duration(180)}
                    exiting={FadeOut.duration(180)}
                    style={[
                        styles.position,
                        !glass && shadows.card,
                        { bottom: bottomPosition },
                        glass && !!undo && styles.actionToast,
                    ]}
                    accessibilityLiveRegion="polite"
                    testID="views-toast"
                >
                    {glass ? (
                        <GlassSurface radius={28} variant="thick" style={contentStyle} blurTarget={blurTarget}>
                            {contents}
                        </GlassSurface>
                    ) : (
                        <View style={[contentStyle, styles.solid]}>{contents}</View>
                    )}
                </Animated.View>
            </View>
        </OverlayPortal>
    )
}

const useStyles = createStyles(({ colors, scheme }) => ({
    position: {
        position: 'absolute',
        alignSelf: 'center',
        maxWidth: '90%',
        borderRadius: radii.pill,
        zIndex: 25,
    },
    actionToast: { width: '90%', maxWidth: 480 },
    toast: {
        minHeight: 44,
        flexDirection: 'row',
        alignItems: 'center',
        gap: 12,
        paddingVertical: 8,
        paddingLeft: 18,
        paddingRight: 8,
    },
    solid: {
        backgroundColor: colors.ink,
        borderRadius: radii.pill,
    },
    withIcon: { paddingLeft: 8 },
    icon: {
        width: 34,
        height: 34,
        borderRadius: 17,
        backgroundColor: colors.sunken,
        alignItems: 'center',
        justifyContent: 'center',
    },
    solo: {
        paddingRight: 18,
    },
    text: {
        flexShrink: 1,
        fontSize: 15,
        lineHeight: 20,
        fontWeight: '600',
        color: colors.onInk,
    },
    glassText: { color: colors.ink },
    actionText: { flex: 1 },
    undo: {
        height: 30,
        paddingHorizontal: 12,
        borderRadius: radii.pill,
        backgroundColor: colors.onAccentTile,
        alignItems: 'center',
        justifyContent: 'center',
    },
    undoText: {
        fontSize: 14,
        fontWeight: '600',
        color: colors.onInk,
    },
    glassUndo: { minHeight: 34, height: 'auto', paddingVertical: 6, backgroundColor: `${colors.accent}26` },
    glassUndoText: { color: scheme === 'dark' ? colors.accent : '#9E3000' },
}))
