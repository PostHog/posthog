import type { ReactElement } from 'react'
import { Text, View } from 'react-native'
import { LiveFilterButton } from '@/features/live/LiveFilterButton'
import type { PostHogStatus } from '@/features/status/usePostHogStatus'
import { GlassBackdrop, glassPressStyle } from '@/ui/GlassSurface'
import { FilterIcon } from '@/ui/icons/FilterIcon'
import { MoreIcon } from '@/ui/icons/MoreIcon'
import { PillControl } from '@/ui/PillControl'
import { Pressable44 } from '@/ui/Pressable44'
import { StatusBarBackground } from '@/ui/StatusBarBackground'
import { createStyles, useColors } from '@/ui/theme'
import { layout, radii, type } from '@/ui/tokens'
import { useAppLayout } from '@/ui/useAppLayout'
import { topOffset, useScreenInsets } from '@/ui/useScreenInsets'

import type { TabHeaderSlot, TabKey } from './tabHeaderStore'

const HEADER_TOP = 64
const HEADER_ROW_HEIGHT = 54
const HEADER_ROW_BOTTOM = HEADER_TOP + HEADER_ROW_HEIGHT
/** Design-frame offset where the scrollable tab heading starts. */
export const TABS_PAGE_TOP = HEADER_TOP
/** Native pull-to-refresh starts below the pinned toolbar. */
export const TABS_HEADER_BOTTOM = HEADER_ROW_BOTTOM + 12
/** The glass menu grows out of the capsule, so its top edge covers the capsule's lower half. */
export const TABS_MENU_TOP = HEADER_TOP + 32

const FILTER_DOT = 8

interface TabsHeaderProps {
    tab: TabKey
    /** Null until the tab's screen publishes its header state. */
    slot: TabHeaderSlot | null
    status: PostHogStatus
    onMore: () => void
    nativeRail?: boolean
    glass?: boolean
    menuOpen?: boolean
}

interface CapsuleFilterProps {
    filter: NonNullable<TabHeaderSlot['filter']>
    glass: boolean
    ghost: boolean
    pressedBackground: string
}

function CapsuleFilter({ filter, glass, ghost, pressedBackground }: CapsuleFilterProps): ReactElement {
    const styles = useStyles()
    if (filter.count === undefined) {
        return (
            <Pressable44
                onPress={filter.onPress}
                accessibilityLabel="Filter and sort"
                accessibilityValue={filter.active ? { text: 'Filters on' } : undefined}
                pressedBackground={pressedBackground}
                style={[styles.button, ghost && styles.ghost]}
                testID="inbox-filter"
            >
                <View>
                    <FilterIcon size={22} />
                    {filter.active ? <View style={styles.filterDot} testID="inbox-filter-active" /> : null}
                </View>
            </Pressable44>
        )
    }
    if (!glass) {
        return <LiveFilterButton count={filter.count} onPress={filter.onPress} />
    }
    // The glass capsule holds icons only, so Live shows its filter count as a badge instead of a label.
    return (
        <Pressable44
            onPress={filter.onPress}
            accessibilityLabel={filter.count ? `Live filters, ${filter.count} active` : 'Live filters'}
            pressedBackground={pressedBackground}
            style={[styles.button, ghost && styles.ghost]}
            testID="live-filter-button"
        >
            <View>
                <FilterIcon size={22} />
                {filter.count ? (
                    <View style={styles.filterCount}>
                        <Text style={styles.filterCountText} numberOfLines={1}>
                            {filter.count}
                        </Text>
                    </View>
                ) : null}
            </View>
        </Pressable44>
    )
}

interface HeaderCapsuleProps {
    glass: boolean
    menuOpen: boolean
    filter: TabHeaderSlot['filter']
    statusUpdate: PostHogStatus['summary']
    indicatorColor: PostHogStatus['indicatorColor']
    onMore: () => void
}

function HeaderCapsule({
    glass,
    menuOpen,
    filter,
    statusUpdate,
    indicatorColor,
    onMore,
}: HeaderCapsuleProps): ReactElement {
    const colors = useColors()
    const styles = useStyles()
    // The open menu covers the capsule's lower half, so the capsule stays behind it as a dimmed ghost.
    const ghost = glass && menuOpen
    // A translucent press fill keeps the glass material visible under the pressed button.
    const pressedBackground = glass ? colors.pressOverlay : colors.subtleFill
    return (
        <PillControl height={HEADER_ROW_HEIGHT} glass={glass}>
            {filter ? (
                <CapsuleFilter filter={filter} glass={glass} ghost={ghost} pressedBackground={pressedBackground} />
            ) : null}
            <Pressable44
                onPress={onMore}
                accessibilityLabel="More"
                accessibilityValue={statusUpdate ? { text: `PostHog status update: ${statusUpdate}` } : undefined}
                pressedBackground={pressedBackground}
                accessibilityState={glass ? { expanded: menuOpen } : undefined}
                style={[styles.button, ghost && [styles.ghost, styles.openMenuButton]]}
                testID="tabs-more"
            >
                <View>
                    <MoreIcon size={22} />
                    {statusUpdate && indicatorColor ? (
                        <View style={[styles.filterDot, { backgroundColor: colors[indicatorColor] }]} />
                    ) : null}
                </View>
            </Pressable44>
        </PillControl>
    )
}

/** Pinned controls shared across tabs. Page headings live in each tab's scrolling content. */
export function TabsHeader({
    tab,
    slot,
    status: { summary: statusUpdate, indicatorColor },
    onMore,
    nativeRail = false,
    glass = false,
    menuOpen = false,
}: TabsHeaderProps): ReactElement | null {
    const colors = useColors()
    const styles = useStyles()
    const insets = useScreenInsets()
    const { paired, inboxExtent, paneAxis } = useAppLayout()
    const editing = slot?.editing ?? null
    const filter = slot?.filter ?? null
    const headerTop = topOffset(insets, HEADER_TOP)
    if (nativeRail) return null
    return (
        <View
            style={[
                styles.header,
                {
                    height: headerTop + HEADER_ROW_HEIGHT,
                    paddingTop: headerTop,
                    maxWidth: tab === 'inbox' && paired && paneAxis === 'row' ? inboxExtent : undefined,
                },
            ]}
        >
            <StatusBarBackground />
            {editing ? (
                <Pressable44
                    onPress={editing.onDone}
                    accessibilityLabel="Done"
                    pressedBackground={glass ? undefined : colors.inkHover}
                    pressedStyle={glass ? glassPressStyle : undefined}
                    style={[styles.done, glass && styles.glassDone]}
                    testID="edit-pins-done"
                >
                    {glass ? <GlassBackdrop radius={23} variant="accent" /> : null}
                    <Text style={[styles.doneText, glass && styles.glassDoneText]}>Done</Text>
                </Pressable44>
            ) : (
                <HeaderCapsule
                    glass={glass}
                    menuOpen={menuOpen}
                    filter={filter}
                    statusUpdate={statusUpdate}
                    indicatorColor={indicatorColor}
                    onMore={onMore}
                />
            )}
        </View>
    )
}

const useStyles = createStyles(({ colors }) => ({
    header: {
        position: 'absolute',
        top: 0,
        left: 0,
        right: 0,
        flexDirection: 'row',
        alignItems: 'center',
        justifyContent: 'flex-end',
        paddingHorizontal: layout.inboxGutter,
        pointerEvents: 'box-none',
    },
    button: {
        width: 56,
        height: 46,
        borderRadius: radii.pill,
        alignItems: 'center',
        justifyContent: 'center',
    },
    // Dims the buttons rather than the capsule, because native glass renders wrong at partial opacity.
    ghost: { opacity: 0.55 },
    openMenuButton: { backgroundColor: colors.pressOverlay },
    filterDot: {
        position: 'absolute',
        top: -1,
        right: -2,
        width: FILTER_DOT,
        height: FILTER_DOT,
        borderRadius: FILTER_DOT / 2,
        backgroundColor: colors.blue,
    },
    filterCount: {
        position: 'absolute',
        top: -6,
        right: -9,
        minWidth: 16,
        height: 16,
        paddingHorizontal: 4,
        borderRadius: 8,
        backgroundColor: colors.blue,
        alignItems: 'center',
        justifyContent: 'center',
    },
    filterCountText: {
        fontSize: 11,
        lineHeight: 16,
        fontWeight: '700',
        color: colors.white,
        fontVariant: ['tabular-nums'],
    },
    done: {
        height: 46,
        paddingHorizontal: 22,
        borderRadius: radii.pill,
        backgroundColor: colors.ink,
        alignItems: 'center',
        justifyContent: 'center',
    },
    glassDone: { backgroundColor: 'transparent' },
    glassDoneText: { color: colors.onAccent },
    doneText: {
        ...type.button,
        color: colors.onInk,
    },
}))
