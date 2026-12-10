import MaskedViewComponent from '@react-native-masked-view/masked-view'
import type { ComponentType, ReactElement, ReactNode } from 'react'
import { Platform, type StyleProp, StyleSheet, View, type ViewProps, type ViewStyle } from 'react-native'

import { VerticalGradient } from './VerticalGradient'

// The upstream declaration extends NativeMethods, which React Native's generated types no longer export.
export const MaskedView = MaskedViewComponent as unknown as ComponentType<ViewProps & { maskElement: ReactElement }>

const RAMP_IN = [
    { key: 'clear', offset: 0, color: '#000000', opacity: 0 },
    { key: 'solid', offset: 1, color: '#000000', opacity: 1 },
] as const

interface FadeMaskProps {
    /** Height of the fade at each edge, in points. */
    top: number
    bottom: number
    style?: StyleProp<ViewStyle>
    children: ReactNode
}

/** Fades its content out at the top and bottom edges, so a list ends softly over glass instead of a hard cut. */
export function FadeMask({ top, bottom, style, children }: FadeMaskProps): ReactElement {
    if (Platform.OS === 'web') {
        const mask = `linear-gradient(to bottom, transparent, #000 ${top}px, #000 calc(100% - ${bottom}px), transparent)`
        return (
            <View style={[style, { maskImage: mask, WebkitMaskImage: mask } as unknown as ViewStyle]}>{children}</View>
        )
    }
    return (
        <MaskedView
            style={style}
            maskElement={
                <View style={styles.column}>
                    <View style={{ height: top }}>
                        <VerticalGradient from="top" stops={RAMP_IN} />
                    </View>
                    <View style={styles.solid} />
                    <View style={{ height: bottom }}>
                        <VerticalGradient from="bottom" stops={RAMP_IN} />
                    </View>
                </View>
            }
        >
            {children}
        </MaskedView>
    )
}

const styles = StyleSheet.create({
    column: { flex: 1 },
    solid: { flex: 1, backgroundColor: '#000000' },
})
