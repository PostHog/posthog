import type { ReactElement, ReactNode } from 'react'
import { type StyleProp, View, type ViewStyle } from 'react-native'

import { useMobileLiquidGlass } from '@/lib/featureFlags'

import { GlassSurface } from './GlassSurface'
import { createStyles } from './theme'
import { radii } from './tokens'

interface PillControlProps {
    children: ReactNode
    height?: number
    glass?: boolean
    style?: StyleProp<ViewStyle>
}

export function PillControl({ children, height = 54, glass, style }: PillControlProps): ReactElement {
    const styles = useStyles()
    const glassEnabled = useMobileLiquidGlass()
    if (glass ?? glassEnabled) {
        return (
            <GlassSurface radius={height / 2} style={[styles.pill, styles.glass, { height }, style]}>
                {children}
            </GlassSurface>
        )
    }
    return <View style={[styles.pill, styles.solid, { height }, style]}>{children}</View>
}

const useStyles = createStyles(({ colors }) => ({
    pill: {
        flexDirection: 'row',
        alignItems: 'center',
    },
    solid: {
        backgroundColor: colors.surface,
        borderWidth: 1,
        borderColor: colors.border,
        borderRadius: radii.pill,
        paddingVertical: 4,
        paddingHorizontal: 6,
    },
    glass: { paddingVertical: 4, paddingHorizontal: 4 },
}))
