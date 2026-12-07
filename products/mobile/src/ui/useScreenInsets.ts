import { Platform } from 'react-native'
import { useSafeAreaInsets } from 'react-native-safe-area-context'

import { useMobileLiquidGlass } from '@/lib/featureFlags'

import { layout } from './tokens'
import { useAppLayout } from './useAppLayout'
import { useNativeRail } from './useNativeRail'

export interface ScreenInsets {
    top: number
    bottom: number
    left: number
    right: number
}

// The web build has no insets, so it uses the prototype frame's status bar and home indicator to look like a phone.
export function useScreenInsets(): ScreenInsets {
    const insets = useSafeAreaInsets()
    if (Platform.OS === 'web') {
        return {
            left: insets.left,
            right: insets.right,
            top: Math.max(insets.top, layout.designStatusBar),
            bottom: Math.max(insets.bottom, layout.designHomeIndicator),
        }
    }
    return insets
}

export function topOffset(insets: Pick<ScreenInsets, 'top'>, designTop: number): number {
    return Math.max(insets.top, layout.minTopInset) + designTop - layout.designStatusBar
}

export function bottomOffset(insets: Pick<ScreenInsets, 'bottom'>, designBottom: number): number {
    return Math.max(insets.bottom + designBottom - layout.designHomeIndicator, layout.minBottomPadding)
}

// The glass bar sits closer to the iOS home indicator than the classic bar.
export const GLASS_TAB_BAR_DESIGN_BOTTOM = 30

export function glassTabBarLift(insets: Pick<ScreenInsets, 'bottom'>, glass: boolean): number {
    if (Platform.OS !== 'android' || !glass) {
        return 0
    }
    const bottomGap = 8
    return Math.max(0, insets.bottom + bottomGap - bottomOffset(insets, GLASS_TAB_BAR_DESIGN_BOTTOM))
}

export function tabBottomOffset(insets: Pick<ScreenInsets, 'bottom'>, glass: boolean): number {
    return bottomOffset(insets, 120) + glassTabBarLift(insets, glass)
}

export function useTabBottomOffset(): number {
    const insets = useScreenInsets()
    const nativeRail = useNativeRail()
    const { rail } = useAppLayout()
    const glass = useMobileLiquidGlass() && !rail
    return nativeRail ? insets.bottom + layout.minBottomPadding : tabBottomOffset(insets, glass)
}
