import { useRouter } from 'expo-router'
import type { ReactElement, RefObject } from 'react'
import type { ViewInstance } from 'react-native'
import type { ChatSheetEntry } from '@/features/chat/chatSheetEvents'
import { useInboxHasUnread } from '@/features/inbox/useInboxUnread'
import { useMobileLiquidGlass, useMobileProductFlags } from '@/lib/featureFlags'
import { useAppLayout } from '@/ui/useAppLayout'
import { BottomBar } from './BottomBar'
import { useNavPins } from './navPinStore'
import { type TabKey, useTabHeaderStore } from './tabHeaderStore'
import { tabRouteName } from './tabRoutes'
import { visibleNavPins } from './visibleNavPins'

interface TabsNavigationProps {
    tab: TabKey
    onNavigate?: (tab: TabKey) => void
    blurTarget?: RefObject<ViewInstance | null>
}

export function TabsNavigation({ tab, onNavigate, blurTarget }: TabsNavigationProps): ReactElement {
    const router = useRouter()
    const pins = useNavPins()
    const flags = useMobileProductFlags()
    const inboxUnread = useInboxHasUnread()
    const { rail } = useAppLayout()
    const glass = useMobileLiquidGlass() && !rail
    const goTo = (target: TabKey): void => {
        if (target === tab) {
            useTabHeaderStore.getState().slots[tab]?.scrollToTop?.()
        } else if (onNavigate) {
            onNavigate(target)
        } else {
            router.navigate(`/(tabs)/${tabRouteName(target)}`)
        }
    }
    return (
        <BottomBar
            selected={tab === 'live' ? 'home' : tab}
            pins={visibleNavPins(pins, tab, flags)}
            inboxUnread={inboxUnread}
            onHome={() => goTo('live')}
            onInbox={() => goTo('inbox')}
            onChats={() => goTo('chats')}
            onViews={() => goTo('views')}
            onPin={goTo}
            onNewChat={() =>
                router.push({
                    pathname: '/chat',
                    params: {
                        entry: 'compose' satisfies ChatSheetEntry,
                        ...(glass ? { presentation: 'composer' } : {}),
                    },
                })
            }
            blurTarget={blurTarget}
        />
    )
}
