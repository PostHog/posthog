import { Platform } from 'react-native'

import { bottomOffset, GLASS_TAB_BAR_DESIGN_BOTTOM, glassTabBarLift, tabBottomOffset } from './useScreenInsets'

describe('Android glass tab bar clearance', () => {
    const originalPlatform = Platform.OS

    afterEach(() => {
        Platform.OS = originalPlatform
    })

    test.each([24, 48])('keeps 8dp above a %idp navigation inset and preserves content clearance', (bottom) => {
        Platform.OS = 'android'
        const insets = { bottom }
        const originalBarBottom = bottomOffset(insets, GLASS_TAB_BAR_DESIGN_BOTTOM)
        const barBottom = originalBarBottom + glassTabBarLift(insets, true)

        expect(barBottom).toBe(bottom + 8)
        expect(tabBottomOffset(insets, true) - barBottom).toBe(tabBottomOffset(insets, false) - originalBarBottom)
    })

    test('keeps the existing minimum distance on a window without a system navigation inset', () => {
        Platform.OS = 'android'
        expect(glassTabBarLift({ bottom: 0 }, true)).toBe(0)
    })

    test.each(['android', 'ios'] as const)('keeps classic offsets on %s', (platform) => {
        Platform.OS = platform
        expect(tabBottomOffset({ bottom: 48 }, false)).toBe(bottomOffset({ bottom: 48 }, 120))
    })

    test('keeps the previous glass offset on iOS', () => {
        Platform.OS = 'ios'
        expect(glassTabBarLift({ bottom: 34 }, true)).toBe(0)
    })
})
