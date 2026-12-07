import { useGlobalSearchParams, useIsFocused, usePathname } from 'expo-router'
import type { ReactElement, ReactNode } from 'react'
import { Platform } from 'react-native'
import { SafeAreaProvider } from 'react-native-safe-area-context'
import { isFloatingComposeRoute } from '@/features/chat/chatPresentation'
import { useMobileLiquidGlass } from '@/lib/featureFlags'
import { MobileScene } from '@/ui/MobileScene'
import { OverlayPortal } from '@/ui/OverlayPortal'
import { useNavigationOverlayStore } from '@/ui/overlayDismiss'
import { ScreenBlur } from '@/ui/ScreenBlur'
import { useNativeRail } from '@/ui/useNativeRail'
import { TabsChrome } from './TabsChrome'
import { TabsNavigation } from './TabsNavigation'
import { type TabKey, useTabHeaderStore } from './tabHeaderStore'

export function TabScene({ children, tab }: { children: ReactNode; tab: TabKey }): ReactElement {
    const routeFocused = useIsFocused()
    const nativeRail = useNativeRail()
    const hideTabBar = useNavigationOverlayStore((state) => state.hiddenTabBarKeys.length > 0)
    const selectedTab = useTabHeaderStore((state) => state.focused)
    const focused = routeFocused && selectedTab === tab
    const pathname = usePathname()
    const params = useGlobalSearchParams()
    // The floating composer takes route focus but leaves the tab visible below it, so the header stays mounted.
    const composing = useMobileLiquidGlass() && pathname === '/chat' && isFloatingComposeRoute(params)
    const header = focused || (composing && selectedTab === tab)
    if (Platform.OS !== 'ios') return <>{children}</>
    return (
        <SafeAreaProvider>
            <MobileScene nativeTab>
                <ScreenBlur chrome={header ? <TabsChrome /> : null}>{children}</ScreenBlur>
                {focused && !nativeRail && !hideTabBar ? (
                    <OverlayPortal>
                        <TabsNavigation tab={tab} />
                    </OverlayPortal>
                ) : null}
            </MobileScene>
        </SafeAreaProvider>
    )
}
