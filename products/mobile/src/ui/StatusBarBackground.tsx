import type { ReactElement } from 'react'
import { StyleSheet, View } from 'react-native'
import { useSafeAreaInsets } from 'react-native-safe-area-context'

import { useColors } from './theme'

/** Keep scrolling text out of the system clock and indicators above the floating buttons. */
export function StatusBarBackground(): ReactElement | null {
    const { top } = useSafeAreaInsets()
    const colors = useColors()
    return top > 0 ? (
        <View
            aria-hidden
            pointerEvents="none"
            style={[styles.inset, { height: top, backgroundColor: colors.background }]}
        />
    ) : null
}

const styles = StyleSheet.create({ inset: { position: 'absolute', top: 0, left: 0, right: 0 } })
