import { type ComponentType, type ReactElement, useCallback, useContext, useEffect, useRef, useState } from 'react'
import { AccessibilityInfo, Platform, Text, View } from 'react-native'
import Animated, { FadeIn, FadeOut } from 'react-native-reanimated'
import { NavToastsContext } from '@/features/tabs/navToasts'
import { useMobileLiquidGlass } from '@/lib/featureFlags'
import { GlassSurface } from '@/ui/GlassSurface'
import type { IconProps } from '@/ui/icons/types'
import { UndoIcon } from '@/ui/icons/UndoIcon'
import { OverlayPortal } from '@/ui/OverlayPortal'
import { Pressable44 } from '@/ui/Pressable44'
import { useScreenBlurTarget } from '@/ui/ScreenBlur'
import { type ColorScheme, createStyles, useColors, useTheme } from '@/ui/theme'
import { radii } from '@/ui/tokens'
import { useAppLayout } from '@/ui/useAppLayout'
import { useOverlayPane } from '@/ui/useOverlayPane'
import { bottomOffset, glassTabBarLift, useScreenInsets } from '@/ui/useScreenInsets'

const SHOW_MS = 2600
/** Long enough to reach Undo after reading the message. */
const SHOW_WITH_UNDO_MS = 4500
/** Design-frame distance from the bottom edge that leaves a 14pt gap above the bottom bar. */
const ABOVE_BAR_BOTTOM = 128
const GLASS_HEIGHT = 52
const GLASS_INSET = 20

// The light accent is too pale for 16pt text on glass, so Undo uses a deeper shade of it.
function undoInk(scheme: ColorScheme, accent: string): string {
    return scheme === 'dark' ? accent : '#D23700'
}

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

interface ToastBodyProps {
    toast: ToastMessage
    onUndo: () => void
}

function SolidToastBody({ toast, onUndo }: ToastBodyProps): ReactElement {
    const colors = useColors()
    const styles = useStyles()
    return (
        <View style={[styles.toast, !toast.undo && styles.solo, styles.solid]}>
            <Text style={styles.text}>{toast.text}</Text>
            {toast.undo ? (
                <Pressable44
                    onPress={onUndo}
                    accessibilityLabel="Undo"
                    pressedBackground={colors.inkHover}
                    style={styles.undo}
                    testID="views-toast-undo"
                >
                    <Text style={styles.undoText}>Undo</Text>
                </Pressable44>
            ) : null}
        </View>
    )
}

function GlassToastBody({ toast, onUndo }: ToastBodyProps): ReactElement {
    const { colors, scheme } = useTheme()
    const styles = useStyles()
    const blurTarget = useScreenBlurTarget()
    const { Icon, undo } = toast
    return (
        <GlassSurface
            radius={GLASS_HEIGHT / 2}
            variant="thick"
            style={[styles.toast, styles.glassToast, !!Icon && styles.withIcon, !!undo && styles.glassWithAction]}
            blurTarget={blurTarget}
        >
            {Icon ? (
                <View style={styles.icon} accessibilityElementsHidden importantForAccessibility="no-hide-descendants">
                    <Icon size={18} color={colors.ink} />
                </View>
            ) : null}
            <Text style={[styles.text, styles.glassText, !!undo && styles.actionText]}>{toast.text}</Text>
            {undo ? (
                <Pressable44
                    onPress={onUndo}
                    accessibilityLabel="Undo"
                    pressedBackground={`${colors.accent}40`}
                    style={[styles.undo, styles.glassUndo]}
                    testID="views-toast-undo"
                >
                    <UndoIcon size={17} color={undoInk(scheme, colors.accent)} />
                    <Text style={[styles.undoText, styles.glassUndoText]}>Undo</Text>
                </Pressable44>
            ) : null}
        </GlassSurface>
    )
}

// On a tab with the glass bar, the toast sits just above the bar instead of at the screen's usual toast height.
function useToastBottom(glass: boolean, bottom: number | undefined): number {
    const insets = useScreenInsets()
    const { rail } = useAppLayout()
    const tabToasts = useContext(NavToastsContext)
    if (glass && tabToasts !== null && !rail && bottom === undefined) {
        return bottomOffset(insets, ABOVE_BAR_BOTTOM) + glassTabBarLift(insets, glass)
    }
    return bottomOffset(insets, bottom ?? (Platform.OS === 'ios' ? 50 : 114))
}

/**
 * A confirmation that can undo an action. It draws through the nearest `OverlayHost`, so a toast from
 * a view's header still sits at the bottom of the screen, above the tab bar and any open sheet.
 */
export function ViewsToast({ toast, onHide, bottom }: ViewsToastProps): ReactElement | null {
    const { shadows } = useTheme()
    const styles = useStyles()
    const pane = useOverlayPane()
    const glass = useMobileLiquidGlass()
    const bottomPosition = useToastBottom(glass, bottom)
    if (!toast) {
        return null
    }
    const onUndo = (): void => {
        onHide()
        toast.undo?.()
    }
    const width = pane.width - GLASS_INSET * 2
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
                        { bottom: bottomPosition },
                        glass
                            ? { maxWidth: width, width: toast.undo ? Math.min(width, 480) : undefined }
                            : shadows.card,
                    ]}
                    accessibilityLiveRegion="polite"
                    testID="views-toast"
                >
                    {glass ? (
                        <GlassToastBody toast={toast} onUndo={onUndo} />
                    ) : (
                        <SolidToastBody toast={toast} onUndo={onUndo} />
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
    glassToast: { minHeight: GLASS_HEIGHT, gap: 10, paddingVertical: 6, paddingLeft: 20, paddingRight: 20 },
    withIcon: { paddingLeft: 8 },
    glassWithAction: { paddingRight: 6 },
    icon: {
        width: 36,
        height: 36,
        borderRadius: 18,
        backgroundColor: `${colors.ink}12`,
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
    glassText: { fontSize: 16, lineHeight: 21, color: colors.ink },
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
    glassUndo: {
        height: 40,
        flexDirection: 'row',
        gap: 6,
        paddingLeft: 13,
        paddingRight: 16,
        backgroundColor: `${colors.accent}24`,
    },
    glassUndoText: { fontSize: 16, color: undoInk(scheme, colors.accent) },
}))
