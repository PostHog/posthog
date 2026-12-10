import type { TextStyle } from 'react-native'

export const roundHogFamily = 'RoundHog'

export function withDefaultFontFamily<T extends TextStyle>(style: T): T {
    return style.fontFamily === undefined && style.fontSize !== undefined
        ? { ...style, fontFamily: roundHogFamily }
        : style
}
