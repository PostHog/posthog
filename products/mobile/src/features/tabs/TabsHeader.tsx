import type { ReactElement } from 'react'
import { Text, View } from 'react-native'
import { LiveFilterButton } from '@/features/live/LiveFilterButton'
import type { PostHogStatus } from '@/features/status/usePostHogStatus'
import { GlassBackdrop, glassPressStyle } from '@/ui/GlassSurface'
import { HEADER_FADE, HeaderBackdrop } from '@/ui/HeaderBackdrop'
import { AnimatedLogomark } from '@/ui/icons/AnimatedLogomark'
import { FilterIcon } from '@/ui/icons/FilterIcon'
import { MoreIcon } from '@/ui/icons/MoreIcon'
import { PillControl } from '@/ui/PillControl'
import { Pressable44 } from '@/ui/Pressable44'
import { RefreshHint } from '@/ui/RefreshHint'
import { createStyles, useColors } from '@/ui/theme'
import { layout, radii, type } from '@/ui/tokens'
import { useAppLayout } from '@/ui/useAppLayout'
import { topOffset, useScreenInsets } from '@/ui/useScreenInsets'

import type { TabHeaderSlot, TabKey } from './tabHeaderStore'

const HEADER_TOP = 64
const HEADER_ROW_HEIGHT = 54
const HEADER_ROW_BOTTOM = HEADER_TOP + HEADER_ROW_HEIGHT
const TITLE_HEIGHT = type.screenTitle.lineHeight ?? 39
const STATUS_HEIGHT = 18
/** The title is centered in the row, so the status line starts at the title's bottom edge. */
const STATUS_TOP = (HEADER_ROW_HEIGHT + TITLE_HEIGHT) / 2
const STATUS_BOTTOM = HEADER_TOP + STATUS_TOP + STATUS_HEIGHT
/** Design-frame offset where a tab's content starts at rest, with or without a status line. */
export const TABS_HEADER_BOTTOM = HEADER_ROW_BOTTOM + 12
/** The glass menu grows out of the capsule, so its top edge covers the capsule's lower half. */
export const TABS_MENU_TOP = HEADER_TOP + 32
const STATUS_PADDING = STATUS_BOTTOM - HEADER_ROW_BOTTOM + HEADER_FADE

const FILTER_DOT = 8
// Home keeps the screen's own name as its title.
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
    const pressedBackground = glass ? colors.pressOverlay : colors.background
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

/**
 * The header of the Home, Inbox, Chats and Views tabs and the pinned lists. The tabs layout draws it once, so the logo, the title and the controls
 * keep their place and their state across a tab switch. The status line is absolutely positioned, so it never moves
 * the title row, and the refresh hint takes its place while it shows, so every tab's content starts at the same offset.
 */
export function TabsHeader({
    tab,
    slot,
    status: { summary: statusUpdate, indicatorColor },
    onMore,
    nativeRail = false,
    glass = false,
    menuOpen = false,
}: TabsHeaderProps): ReactElement {
    const colors = useColors()
    const styles = useStyles()
    const insets = useScreenInsets()
    const { paired, inboxExtent, paneAxis } = useAppLayout()
    const editing = slot?.editing ?? null
    const status = slot?.status ?? null
    const hint = editing ? null : (slot?.hint ?? null)
    const filter = slot?.filter ?? null
    const withStatus = status !== null
    const headerTop = topOffset(insets, HEADER_TOP)
    return (
        <View
            style={[
                styles.header,
                {
                    paddingTop: headerTop,
                    paddingBottom: withStatus ? STATUS_PADDING : HEADER_FADE,
                    maxWidth: tab === 'inbox' && paired && paneAxis === 'row' ? inboxExtent : undefined,
                },
            ]}
        >
            <HeaderBackdrop fadeStart={headerTop + HEADER_ROW_HEIGHT} />
            <View style={styles.titleStack}>
                <View style={styles.titleGroup}>
                    <View
                        accessible
                        accessibilityRole="image"
                        accessibilityLabel="PostHog"
                        accessibilityState={{ busy: slot?.refreshing ?? false }}
                        testID="tabs-logomark"
                    >
                        <AnimatedLogomark height={18} animate={slot?.refreshing ?? false} />
                    </View>
                    <Text style={styles.title} numberOfLines={1} accessibilityRole="header" testID="tabs-title">
                        {editing ? editing.title : TITLES[tab]}
                    </Text>
                </View>
                {hint ? (
                    <RefreshHint text={hint} style={styles.hint} testID={`${tab}-refresh-hint`} />
                ) : status !== null ? (
                    <Text style={styles.status} numberOfLines={1} accessibilityRole="text" testID={`${tab}-updated`}>
                        {status}
                    </Text>
                ) : null}
            </View>
            {nativeRail ? null : editing ? (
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
        justifyContent: 'space-between',
        gap: 10,
        paddingHorizontal: layout.inboxGutter,
        pointerEvents: 'box-none',
    },
    titleStack: {
        flex: 1,
        minWidth: 0,
        height: HEADER_ROW_HEIGHT,
    },
    titleGroup: {
        marginLeft: 7.5,
        height: HEADER_ROW_HEIGHT,
        flexDirection: 'row',
        alignItems: 'center',
        gap: 12,
    },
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
        lineHeight: STATUS_HEIGHT,
        color: colors.tertiary,
        fontVariant: ['tabular-nums'],
    },
    hint: {
        position: 'absolute',
        top: STATUS_TOP + 1,
        left: 0,
        right: 0,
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
