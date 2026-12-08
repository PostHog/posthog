import type { ReactElement, ReactNode } from 'react'
import { View } from 'react-native'

import { groupedRowLayout } from './GroupedListRow'
import { createStyles } from './theme'
import { radii } from './tokens'

interface IconTileProps {
    children: ReactNode
    muted?: boolean
    variant?: 'grouped'
}

export function IconTile({ children, muted = false, variant }: IconTileProps): ReactElement {
    const styles = useStyles()
    return <View style={[styles.tile, muted && styles.muted, variant === 'grouped' && styles.grouped]}>{children}</View>
}

const useStyles = createStyles(({ colors }) => ({
    // 38pt content box plus a 1pt border on each side, as the prototype renders it.
    tile: {
        width: 40,
        height: 40,
        borderRadius: radii.tile,
        borderWidth: 1,
        borderColor: colors.border,
        backgroundColor: colors.surface,
        alignItems: 'center',
        justifyContent: 'center',
    },
    grouped: {
        width: groupedRowLayout.iconSize,
        height: groupedRowLayout.iconSize,
        borderRadius: 12,
        borderWidth: 0,
        backgroundColor: colors.sunken,
    },
    muted: {
        backgroundColor: colors.pressed,
    },
}))
