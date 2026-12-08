import type { ReactElement, ReactNode } from 'react'
import { StyleSheet, View, type ViewStyle } from 'react-native'

import { pageCardStyle } from './pageCardStyle'
import { createStyles } from './theme'
import { radii } from './tokens'

/** Where a row sits in its rounded group, so the group reads as one card. */
export type GroupPosition = 'only' | 'first' | 'middle' | 'last'

export function groupPosition(index: number, count: number): GroupPosition {
    if (count <= 1) {
        return 'only'
    }
    return index === 0 ? 'first' : index === count - 1 ? 'last' : 'middle'
}

const CORNERS: Record<Exclude<GroupPosition, 'only'>, ViewStyle> = {
    first: { borderRadius: 0, borderTopLeftRadius: radii.pageCard, borderTopRightRadius: radii.pageCard },
    middle: { borderRadius: 0 },
    last: { borderRadius: 0, borderBottomLeftRadius: radii.pageCard, borderBottomRightRadius: radii.pageCard },
}

/** Each row draws a slice of the card so the list can keep virtualizing one row at a time. */
export function GroupFrame({
    position,
    children,
    dividerInset,
}: {
    position: GroupPosition
    children: ReactNode
    dividerInset?: number
}): ReactElement {
    const styles = useStyles()
    if (position === 'only') {
        return <View style={styles.card}>{children}</View>
    }
    const first = position === 'first'
    const last = position === 'last'
    return (
        <View>
            <View pointerEvents="none" style={[styles.shadowClip, first && styles.clipTop, last && styles.clipBottom]}>
                <View
                    style={[styles.shadowCaster, CORNERS[position], first && styles.castTop, last && styles.castBottom]}
                />
            </View>
            <View style={[styles.face, CORNERS[position]]}>
                {children}
                {dividerInset !== undefined && !last ? (
                    <View pointerEvents="none" style={[styles.divider, { left: dividerInset }]} />
                ) : null}
            </View>
        </View>
    )
}

export const groupedRowLayout = {
    padding: 14,
    iconSize: 36,
    gap: 12,
}

export const groupedRowTextInset = groupedRowLayout.padding + groupedRowLayout.iconSize + groupedRowLayout.gap

const SHADOW_GUTTER = 24
const SHADOW_END = 32

const useStyles = createStyles(({ colors }) => ({
    card: { ...pageCardStyle(colors), overflow: 'hidden' },
    face: {
        backgroundColor: colors.surface,
        borderCurve: 'continuous',
        overflow: 'hidden',
    },
    // Clip at each join so this row's shadow cannot paint across the next or previous row.
    shadowClip: {
        position: 'absolute',
        top: 0,
        bottom: 0,
        left: -SHADOW_GUTTER,
        right: -SHADOW_GUTTER,
        overflow: 'hidden',
    },
    clipTop: { top: -SHADOW_END },
    clipBottom: { bottom: -SHADOW_END },
    // Extend past the joined edges so the side shadow stays even at the seams.
    shadowCaster: {
        ...pageCardStyle(colors),
        position: 'absolute',
        top: -SHADOW_END,
        bottom: -SHADOW_END,
        left: SHADOW_GUTTER,
        right: SHADOW_GUTTER,
    },
    castTop: { top: SHADOW_END },
    castBottom: { bottom: SHADOW_END },
    divider: {
        position: 'absolute',
        right: 0,
        bottom: 0,
        height: StyleSheet.hairlineWidth,
        backgroundColor: colors.rowDivider,
    },
}))
