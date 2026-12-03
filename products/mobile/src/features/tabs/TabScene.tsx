import { useIsFocused } from 'expo-router'
import type { ReactElement, ReactNode } from 'react'
import { Platform } from 'react-native'
import { SafeAreaProvider } from 'react-native-safe-area-context'
import { MobileScene } from '@/ui/MobileScene'
import { OverlayPortal } from '@/ui/OverlayPortal'
import { ScreenBlur } from '@/ui/ScreenBlur'
import { useNativeRail } from '@/ui/useNativeRail'
import { TabsChrome } from './TabsChrome'
import { TabsNavigation } from './TabsNavigation'
import { type TabKey, useTabHeaderStore } from './tabHeaderStore'

export function TabScene({ children, tab }: { children: ReactNode; tab: TabKey }): ReactElement {
    const routeFocused = useIsFocused()
    const nativeRail = useNativeRail()
    const selectedTab = useTabHeaderStore((state) => state.focused)
    const focused = routeFocused && selectedTab === tab
    if (Platform.OS !== 'ios') return <>{children}</>
    return (
        // The native tab can already exclude the rail. Read the safe area inside its stack to avoid applying it twice.
        <SafeAreaProvider>
            <MobileScene animateWidth>
                <ScreenBlur chrome={focused ? <TabsChrome /> : null}>{children}</ScreenBlur>
                {focused && !nativeRail ? (
                    <OverlayPortal>
                        <TabsNavigation tab={tab} />
                    </OverlayPortal>
                ) : null}
            </MobileScene>
        </SafeAreaProvider>
    )
}
