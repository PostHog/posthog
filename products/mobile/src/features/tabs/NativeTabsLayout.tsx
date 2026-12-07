import { useSegments } from 'expo-router'
import { NativeTabs } from 'expo-router/native-tabs'
import { type ReactElement, useRef } from 'react'
import { useInboxHasUnread } from '@/features/inbox/useInboxUnread'
import { trackLiveOpened } from '@/features/live/analytics'
import { useViewsOpenedEvent } from '@/features/views/list/useViewsOpenedEvent'
import { track } from '@/lib/analytics'
import { useMobileProductFlags } from '@/lib/featureFlags'
import { nativeIcons } from '@/ui/icons/nativeIcons'
import { useNavigationOverlayStore } from '@/ui/overlayDismiss'
import { useTheme } from '@/ui/theme'
import { useNativeRail } from '@/ui/useNativeRail'
import { isNavPin, NAV_PINS, useNavPins } from './navPinStore'
import { type TabKey, useTabHeaderStore } from './tabHeaderStore'
import { BAR_TABS, tabForRoute, tabRouteName } from './tabRoutes'
import { visibleNavPins } from './visibleNavPins'

const LABELS: Record<TabKey, string> = {
    live: 'Home',
    inbox: 'Inbox',
    chats: 'Chats',
    views: 'Views',
    errors: 'Errors',
    replay: 'Sessions',
    web_analytics: 'Web analytics',
    experiments: 'Experiments',
}
const ICONS = {
    live: nativeIcons.home,
    inbox: nativeIcons.inbox,
    chats: nativeIcons.chats,
    views: nativeIcons.views,
    errors: nativeIcons.errors,
    replay: nativeIcons.replay,
    web_analytics: nativeIcons.webAnalytics,
    experiments: nativeIcons.experiments,
} satisfies Record<TabKey, unknown>
const TEST_IDS: Record<TabKey, string> = {
    live: 'inbox-nav-home',
    inbox: 'nav-inbox',
    chats: 'inbox-nav-chat',
    views: 'inbox-nav-views',
    errors: 'nav-pin-errors',
    replay: 'nav-pin-replay',
    web_analytics: 'nav-pin-web_analytics',
    experiments: 'nav-pin-experiments',
}

export function NativeTabsLayout(): ReactElement {
    const { colors, scheme } = useTheme()
    const nativeRail = useNativeRail()
    const blocked = useNavigationOverlayStore((state) => state.keys.length > 0)
    const lastFocused = useRef<TabKey | null>(null)
    const focused = useTabHeaderStore((state) => state.focused)
    const pins = useNavPins()
    const flags = useMobileProductFlags()
    const segments: readonly string[] = useSegments()
    const [group, route] = segments
    const inboxUnread = useInboxHasUnread()
    // The navigator may keep the first listeners it gets, so the focus listener reads the dot through a ref.
    const inboxUnreadRef = useRef(inboxUnread)
    inboxUnreadRef.current = inboxUnread
    const shownPins = visibleNavPins(pins, group === '(tabs)' ? tabForRoute(route) : focused, flags)
    // Every pinnable tab stays registered, the shown pin first so it takes the slot after Views.
    const tabs: TabKey[] = [...BAR_TABS, ...new Set([...shownPins, ...NAV_PINS])]
    useViewsOpenedEvent(focused === 'views')
    return (
        <NativeTabs
            hidden={!nativeRail}
            disableHiddenAnimation
            tintColor={colors.ink}
            iconColor={colors.ink}
            preferredPlacement="tabBar"
            screenListeners={({ route }) => ({
                focus: () => {
                    const tab = tabForRoute(route.name)
                    useTabHeaderStore.getState().setFocused(tab)
                    if (lastFocused.current === tab) return
                    lastFocused.current = tab
                    if (tab === 'live') trackLiveOpened({ from: 'tab', chrome: 'tab' })
                    if (tab === 'inbox') track('mobile_inbox_opened', { had_unread: inboxUnreadRef.current })
                    if (tab === 'chats') track('mobile_chats_opened')
                },
            })}
        >
            {tabs.map((tab) => (
                <NativeTabs.Trigger
                    key={tab}
                    name={tabRouteName(tab)}
                    disabled={blocked}
                    hidden={isNavPin(tab) && !shownPins.includes(tab)}
                    testID={TEST_IDS[tab]}
                    accessibilityLabel={tab === 'inbox' && inboxUnread ? 'Inbox, unread reports' : LABELS[tab]}
                    disableAutomaticContentInsets
                    disablePopToTop
                >
                    <NativeTabs.Trigger.Icon
                        src={tab === 'inbox' && inboxUnread ? nativeIcons.inboxUnread[scheme] : ICONS[tab]}
                        renderingMode={tab === 'inbox' && inboxUnread ? 'original' : 'template'}
                    />
                    <NativeTabs.Trigger.Label hidden>{LABELS[tab]}</NativeTabs.Trigger.Label>
                </NativeTabs.Trigger>
            ))}
        </NativeTabs>
    )
}
