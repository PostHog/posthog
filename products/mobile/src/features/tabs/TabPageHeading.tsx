import type { ReactElement } from 'react'
import { Text, View } from 'react-native'

import { AnimatedLogomark } from '@/ui/icons/AnimatedLogomark'
import { RefreshHint } from '@/ui/RefreshHint'
import { createStyles } from '@/ui/theme'
import { type } from '@/ui/tokens'
import { useNativeRail } from '@/ui/useNativeRail'

import { type TabKey, useTabHeaderStore } from './tabHeaderStore'

const HEADING_ROW_HEIGHT = 54
const STATUS_TOP = (HEADING_ROW_HEIGHT + (type.screenTitle.lineHeight ?? 39)) / 2

const TITLES: Record<TabKey, string> = {
    live: 'Live',
    inbox: 'Inbox',
    chats: 'Chats',
    views: 'Views',
    errors: 'Errors',
    replay: 'Sessions',
    web_analytics: 'Web analytics',
    experiments: 'Experiments',
}

/** Render inside the tab's scroll container so the heading can move independently of its controls. */
export function TabPageHeading({ tab }: { tab: TabKey }): ReactElement {
    const slot = useTabHeaderStore((state) => state.slots[tab])
    const styles = useStyles()
    const nativeRail = useNativeRail()
    const editing = slot?.editing
    const hint = editing ? null : slot?.hint
    const refreshing = slot?.refreshing ?? false
    return (
        <View style={styles.heading}>
            <View
                style={[
                    styles.titleGroup,
                    !nativeRail && (slot?.filter || editing ? styles.multiControlSpace : styles.menuSpace),
                ]}
            >
                <View
                    accessible
                    accessibilityRole="image"
                    accessibilityLabel="PostHog"
                    accessibilityState={{ busy: refreshing }}
                    testID={`tabs-${tab}-logomark`}
                >
                    <AnimatedLogomark height={18} animate={refreshing} />
                </View>
                <Text style={styles.title} numberOfLines={1} accessibilityRole="header" testID={`tabs-${tab}-title`}>
                    {editing?.title ?? TITLES[tab]}
                </Text>
            </View>
            {hint ? (
                <RefreshHint text={hint} style={styles.hint} testID={`${tab}-refresh-hint`} />
            ) : slot?.status ? (
                <Text style={styles.status} numberOfLines={1} accessibilityRole="text" testID={`${tab}-updated`}>
                    {slot.status}
                </Text>
            ) : null}
        </View>
    )
}

const useStyles = createStyles(({ colors }) => ({
    heading: {
        minHeight: 66,
    },
    titleGroup: {
        marginLeft: 7.5,
        minHeight: HEADING_ROW_HEIGHT,
        flexDirection: 'row',
        alignItems: 'center',
        gap: 12,
    },
    menuSpace: { paddingRight: 80 },
    multiControlSpace: { paddingRight: 136 },
    title: {
        ...type.screenTitle,
        color: colors.ink,
        flexShrink: 1,
    },
    status: {
        position: 'absolute',
        top: STATUS_TOP,
        left: 0,
        right: 0,
        fontSize: 13,
        lineHeight: 18,
        color: colors.tertiary,
        fontVariant: ['tabular-nums'],
    },
    hint: { position: 'absolute', top: STATUS_TOP + 1, left: 0, right: 0 },
}))
