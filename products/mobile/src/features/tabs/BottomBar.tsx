import type { ComponentType, ReactElement, RefObject } from 'react'
import { Text, useWindowDimensions, View, type ViewInstance } from 'react-native'

import { useMobileLiquidGlass } from '@/lib/featureFlags'

import { BlurEdge } from '@/ui/BlurEdge'
import { FadeEdge } from '@/ui/FadeEdge'
import { GlassBackdrop, GlassGroup, GlassSurface } from '@/ui/GlassSurface'
import { glassSelectionInk } from '@/ui/glassMaterial'
import { ComposeIcon } from '@/ui/icons/ComposeIcon'
import { ErrorTriangleIcon } from '@/ui/icons/ErrorTriangleIcon'
import { FlaskIcon } from '@/ui/icons/FlaskIcon'
import { GlobeIcon } from '@/ui/icons/GlobeIcon'
import { HomeIcon } from '@/ui/icons/HomeIcon'
import { InboxIcon } from '@/ui/icons/InboxIcon'
import { RecordingIcon } from '@/ui/icons/RecordingIcon'
import { SpacesIcon } from '@/ui/icons/SpacesIcon'
import type { IconProps } from '@/ui/icons/types'
import { ViewsIcon } from '@/ui/icons/ViewsIcon'
import { Pressable44 } from '@/ui/Pressable44'
import { useScreenBlurTarget } from '@/ui/ScreenBlur'
import { createStyles, useTheme } from '@/ui/theme'
import { iconSizes, layout, radii, type } from '@/ui/tokens'
import { useAppLayout } from '@/ui/useAppLayout'
import { bottomOffset, GLASS_TAB_BAR_DESIGN_BOTTOM, glassTabBarLift, useScreenInsets } from '@/ui/useScreenInsets'

import type { NavPin } from './navPinStore'

export type BottomBarSlot = 'home' | 'inbox' | 'chats' | 'views' | NavPin

interface BottomBarProps {
    selected: BottomBarSlot
    /** Slots after Views, in pin order. */
    pins: readonly NavPin[]
    /** Draws a dot on the Inbox slot. */
    inboxUnread: boolean
    onHome: () => void
    onInbox: () => void
    onChats: () => void
    onViews: () => void
    onPin: (pin: NavPin) => void
    onNewChat?: () => void
    blurTarget?: RefObject<ViewInstance | null>
}

const BAR_GUTTER = 20
const BAR_GAP = 10
const SLOT_MIN = 44
const UNREAD_DOT = 8
const GLASS_UNREAD_DOT = 12
const BAR_HEIGHT = 64
const GLASS_SLOT_HEIGHT = 50
const GLASS_CHAT_HEIGHT = 58
const RAIL_SLOT_HEIGHT = 46
const RAIL_CHAT_HEIGHT = 56

function ErrorsNavIcon(props: IconProps): ReactElement {
    return <ErrorTriangleIcon strokeWidth={2} {...props} />
}

function ReplayNavIcon(props: IconProps): ReactElement {
    return <RecordingIcon strokeWidth={2} {...props} />
}

function WebAnalyticsNavIcon(props: IconProps): ReactElement {
    return <GlobeIcon strokeWidth={2} {...props} />
}

function ExperimentsNavIcon(props: IconProps): ReactElement {
    return <FlaskIcon strokeWidth={2} {...props} />
}

const PIN_SLOTS: Record<NavPin, { label: string; Icon: ComponentType<IconProps> }> = {
    errors: { label: 'Errors', Icon: ErrorsNavIcon },
    replay: { label: 'Sessions', Icon: ReplayNavIcon },
    web_analytics: { label: 'Web analytics', Icon: WebAnalyticsNavIcon },
    experiments: { label: 'Experiments', Icon: ExperimentsNavIcon },
}

interface NavSlotProps {
    label: string
    Icon: ComponentType<IconProps>
    onPress: () => void
    selected: boolean
    rail: boolean
    glass: boolean
    unread?: boolean
    testID: string
}

function NavSlot({ label, Icon, onPress, selected, rail, glass, unread = false, testID }: NavSlotProps): ReactElement {
    const { colors, scheme } = useTheme()
    const styles = useStyles()
    const tinted = glass && selected
    return (
        <Pressable44
            onPress={onPress}
            accessibilityRole="tab"
            accessibilityLabel={label}
            accessibilityValue={unread ? { text: 'Unread reports' } : undefined}
            accessibilityState={{ selected }}
            pressedBackground={glass ? undefined : colors.subtleFill}
            pressedStyle={glass ? styles.glassPressed : undefined}
            style={[
                styles.slot,
                rail && styles.railSlot,
                glass && !rail && styles.glassSlot,
                selected && !glass && styles.slotSelected,
            ]}
            haptic={selected ? undefined : 'selection'}
            testID={testID}
        >
            {tinted ? (
                <GlassBackdrop variant="selection" radius={(rail ? RAIL_SLOT_HEIGHT : GLASS_SLOT_HEIGHT) / 2} />
            ) : null}
            <View>
                <Icon size={iconSizes.navigation} color={tinted ? glassSelectionInk(scheme) : undefined} />
                {unread ? (
                    <View style={[styles.unreadDot, glass && styles.glassUnreadDot]} testID={`${testID}-unread`} />
                ) : null}
            </View>
        </Pressable44>
    )
}

export function BottomBar({
    selected,
    pins,
    inboxUnread,
    onHome,
    onInbox,
    onChats,
    onViews,
    onPin,
    onNewChat,
    blurTarget,
}: BottomBarProps): ReactElement {
    const { colors, shadows } = useTheme()
    const styles = useStyles()
    const insets = useScreenInsets()
    const { rail, railSide, contentWidth } = useAppLayout()
    const { fontScale } = useWindowDimensions()
    const screenTarget = useScreenBlurTarget()
    const glass = useMobileLiquidGlass()
    const railHeight = (4 + pins.length) * 52 + 12
    const navMinWidth = (4 + pins.length) * SLOT_MIN + 14
    const labeledChatWidth = 40 + iconSizes.navigation + 10 + 40 * fontScale
    const compactChat = rail || contentWidth < BAR_GUTTER * 2 + navMinWidth + BAR_GAP + labeledChatWidth
    const slots = [
        // These testIDs are used by the Argent demo flows.
        { key: 'home', label: 'Home', Icon: HomeIcon, onPress: onHome, testID: 'inbox-nav-home' },
        { key: 'inbox', label: 'Inbox', Icon: InboxIcon, onPress: onInbox, unread: inboxUnread, testID: 'nav-inbox' },
        { key: 'chats', label: 'Chats', Icon: SpacesIcon, onPress: onChats, testID: 'inbox-nav-chat' },
        { key: 'views', label: 'Views', Icon: ViewsIcon, onPress: onViews, testID: 'inbox-nav-views' },
        ...pins.map((pin) => ({
            key: pin,
            ...PIN_SLOTS[pin],
            onPress: () => onPin(pin),
            testID: `nav-pin-${pin}`,
        })),
    ].map(({ key, ...slot }) => <NavSlot key={key} {...slot} selected={selected === key} rail={rail} glass={glass} />)
    const chat = onNewChat ? (
        <Pressable44
            onPress={onNewChat}
            accessibilityLabel="Chat"
            pressedBackground={glass ? undefined : colors.inkHover}
            pressedStyle={glass ? styles.glassPressed : undefined}
            style={[
                styles.chat,
                glass ? !rail && styles.glassChat : [styles.solidChat, shadows.fab],
                compactChat && styles.compactChat,
                compactChat && glass && !rail && styles.glassCompactChat,
            ]}
            haptic="selection"
            testID="inbox-chat"
        >
            <ComposeIcon size={iconSizes.navigation} color={glass ? colors.onAccent : colors.onInk} />
            {compactChat ? null : <Text style={[styles.chatText, glass && styles.glassChatText]}>Chat</Text>}
        </Pressable44>
    ) : null
    return (
        <View
            style={[
                styles.bar,
                {
                    paddingBottom:
                        bottomOffset(insets, glass ? GLASS_TAB_BAR_DESIGN_BOTTOM : 34) + glassTabBarLift(insets, glass),
                },
                rail && {
                    top: insets.top + 24,
                    bottom: insets.bottom + 16,
                    left: railSide === 'left' ? 8 : contentWidth + 8,
                    right: railSide === 'right' ? 8 : undefined,
                    width: 64,
                    paddingHorizontal: 0,
                    paddingTop: 0,
                    paddingBottom: 0,
                    flexDirection: 'column',
                    justifyContent: 'flex-end',
                },
            ]}
        >
            {rail ? null : glass ? (
                <BlurEdge
                    direction="up"
                    solid={0}
                    curve="smooth"
                    intensity={8}
                    blurTarget={blurTarget ?? screenTarget}
                />
            ) : (
                <>
                    <BlurEdge direction="up" solid={0.6} />
                    <FadeEdge direction="up" solid={0.6} opacity={layout.chromeTint} />
                </>
            )}
            {glass ? (
                <GlassGroup style={[styles.glassGroup, rail && styles.glassRailGroup]} spacing={BAR_GAP}>
                    <GlassSurface
                        radius={BAR_HEIGHT / 2}
                        style={rail ? { width: 64, height: railHeight } : styles.glassNav}
                        blurTarget={blurTarget ?? screenTarget}
                    >
                        <View accessibilityRole="tablist" style={rail ? styles.glassRailSlots : styles.glassSlots}>
                            {slots}
                        </View>
                    </GlassSurface>
                    {chat ? (
                        <GlassSurface
                            radius={(rail ? RAIL_CHAT_HEIGHT : GLASS_CHAT_HEIGHT) / 2}
                            variant="accent"
                            interactive
                            blurTarget={blurTarget ?? screenTarget}
                        >
                            {chat}
                        </GlassSurface>
                    ) : null}
                </GlassGroup>
            ) : (
                <>
                    <View
                        style={[
                            styles.nav,
                            !rail && styles.bottomNav,
                            shadows.floatingBar,
                            rail && [styles.railNav, { height: railHeight }],
                        ]}
                        accessibilityRole="tablist"
                    >
                        {slots}
                    </View>
                    {chat}
                </>
            )}
        </View>
    )
}

const useStyles = createStyles(({ colors, scheme }) => ({
    bar: {
        position: 'absolute',
        left: 0,
        right: 0,
        bottom: 0,
        flexDirection: 'row',
        alignItems: 'center',
        justifyContent: 'space-between',
        gap: BAR_GAP,
        paddingTop: 28,
        paddingHorizontal: BAR_GUTTER,
        pointerEvents: 'box-none',
    },
    // 54pt content box plus 4pt padding and a 1pt border on each side.
    nav: {
        alignItems: 'center',
        justifyContent: 'space-around',
        backgroundColor: colors.surface,
        borderWidth: 1,
        borderColor: colors.border,
        borderRadius: radii.pill,
        paddingVertical: 4,
        paddingHorizontal: 6,
    },
    bottomNav: {
        flex: 1,
        height: BAR_HEIGHT,
        flexDirection: 'row',
    },
    railNav: {
        width: 64,
        flexDirection: 'column',
        paddingVertical: 8,
        gap: 6,
    },
    glassGroup: {
        flex: 1,
        flexDirection: 'row',
        alignItems: 'center',
        gap: BAR_GAP,
        pointerEvents: 'box-none',
    },
    glassRailGroup: { flex: 0, flexDirection: 'column' },
    glassRailSlots: { flex: 1, alignItems: 'center', justifyContent: 'space-around', paddingVertical: 8, gap: 6 },
    glassNav: {
        flex: 1,
        height: BAR_HEIGHT,
    },
    glassSlots: {
        flex: 1,
        flexDirection: 'row',
        alignItems: 'center',
        justifyContent: 'space-around',
        paddingHorizontal: 7,
    },
    // Slots shrink below the handoff's 72pt on phones narrower than the 402pt prototype frame, never below 44pt.
    slot: {
        flexBasis: 72,
        flexShrink: 1,
        minWidth: SLOT_MIN,
        height: RAIL_SLOT_HEIGHT,
        borderRadius: radii.pill,
        alignItems: 'center',
        justifyContent: 'center',
    },
    slotSelected: {
        backgroundColor: colors.sunken,
    },
    railSlot: { flexBasis: 'auto', flexShrink: 0, width: RAIL_SLOT_HEIGHT },
    // Glass slots share the capsule evenly, so the selected platter keeps the bar's 7pt inset at either end.
    glassSlot: { flexGrow: 1, flexBasis: 0, height: GLASS_SLOT_HEIGHT, borderRadius: GLASS_SLOT_HEIGHT / 2 },
    glassPressed: { opacity: 0.8 },
    unreadDot: {
        position: 'absolute',
        top: -1,
        right: -2,
        width: UNREAD_DOT,
        height: UNREAD_DOT,
        borderRadius: UNREAD_DOT / 2,
        backgroundColor: colors.blue,
    },
    // The ring in the page color keeps the dot apart from the selected tint under it.
    glassUnreadDot: {
        top: -3.5,
        right: -4.5,
        width: GLASS_UNREAD_DOT,
        height: GLASS_UNREAD_DOT,
        borderRadius: GLASS_UNREAD_DOT / 2,
        borderWidth: 1.5,
        borderColor: scheme === 'dark' ? colors.background : colors.surface,
    },
    chat: {
        height: RAIL_CHAT_HEIGHT,
        flexDirection: 'row',
        alignItems: 'center',
        gap: 10,
        paddingLeft: 18,
        paddingRight: 20,
        borderRadius: radii.pill,
    },
    solidChat: {
        backgroundColor: colors.ink,
        borderWidth: 1,
        borderColor: colors.ink,
    },
    glassChat: { height: GLASS_CHAT_HEIGHT, borderRadius: GLASS_CHAT_HEIGHT / 2, gap: 9, paddingRight: 22 },
    compactChat: { width: RAIL_CHAT_HEIGHT, paddingLeft: 0, paddingRight: 0, justifyContent: 'center' },
    glassCompactChat: { width: GLASS_CHAT_HEIGHT },
    glassChatText: { color: colors.onAccent },
    chatText: {
        ...type.button,
        color: colors.onInk,
    },
}))
