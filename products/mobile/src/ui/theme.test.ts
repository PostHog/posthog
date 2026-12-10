import { act, renderHook } from '@testing-library/react-native'
import { useColorScheme } from 'react-native'

import { useAppearanceStore } from '@/ui/appearanceStore'

import { createStyles, darkColors, lightColors, useColorSchemeName } from './theme'
import { fonts } from './tokens'

const COLOR = /^(#[0-9A-F]{6}|rgba\(\d{1,3},\d{1,3},\d{1,3},(0|1|0?\.\d+)\))$/

describe('theme', () => {
    afterEach(() => {
        jest.mocked(useColorScheme).mockReturnValue('light')
        act(() => useAppearanceStore.setState({ appearance: 'system' }))
    })

    test('both palettes define every token as a hex or rgba color', () => {
        expect(Object.keys(darkColors).sort()).toEqual(Object.keys(lightColors).sort())
        for (const value of [...Object.values(lightColors), ...Object.values(darkColors)]) {
            expect(value).toMatch(COLOR)
        }
    })

    test('createStyles builds one sheet per scheme and reuses it', () => {
        const useStyles = createStyles(({ colors }) => ({ card: { backgroundColor: colors.surface } }))
        const { result, rerender } = renderHook(() => useStyles())
        const light = result.current
        rerender({})
        expect(result.current).toBe(light)

        jest.mocked(useColorScheme).mockReturnValue('dark')
        rerender({})
        const dark = result.current
        expect(dark.card.backgroundColor).toBe(darkColors.surface)
        expect(light.card.backgroundColor).toBe(lightColors.surface)
        rerender({})
        expect(result.current).toBe(dark)
    })

    test('sized text uses RoundHog while explicit fonts and weight overrides stay intact', () => {
        const useStyles = createStyles(() => ({
            body: { fontSize: 15 },
            code: { fontSize: 13, fontFamily: fonts.mono },
            strong: { fontWeight: '700' },
        }))
        const { result } = renderHook(() => useStyles())
        expect(result.current.body).toEqual({ fontSize: 15, fontFamily: fonts.sans })
        expect(result.current.code).toEqual({ fontSize: 13, fontFamily: fonts.mono })
        expect(result.current.strong).toEqual({ fontWeight: '700' })
    })

    test('an Appearance override wins over the device scheme', () => {
        const { result } = renderHook(() => useColorSchemeName())
        expect(result.current).toBe('light')

        act(() => useAppearanceStore.setState({ appearance: 'dark' }))
        expect(result.current).toBe('dark')
    })
})
