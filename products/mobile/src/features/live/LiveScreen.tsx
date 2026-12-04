import { useFocusEffect } from 'expo-router'
import { type ReactElement, useCallback, useEffect, useRef, useState } from 'react'
import { Linking, Platform, RefreshControl, ScrollView, type ScrollViewInstance, Text, View } from 'react-native'

import type { ProjectScope } from '@/api/reports'
import { useInternalUsersFilter } from '@/features/settings/internalUsersPreference'
import type { NavChrome } from '@/features/tabs/navPinStore'
import { TabHeaderPublisher } from '@/features/tabs/TabHeaderPublisher'
import { TABS_HEADER_BOTTOM } from '@/features/tabs/TabsHeader'
import { HeaderMenu } from '@/features/views/screen/HeaderMenu'
import { ViewChrome } from '@/features/views/screen/ViewChrome'
import { useViewBack, ViewScreenFrame } from '@/features/views/screen/ViewScreenFrame'
import { ViewSkeleton } from '@/features/views/screen/ViewSkeleton'
import { useViewsContext } from '@/features/views/useViewsContext'
import { ViewsReauthState } from '@/features/views/ViewsReauthState'
import { type Toasts, useToasts, ViewsToast } from '@/features/views/ViewsToast'
import { viewWebUrl } from '@/features/views/webLinks'
import { safeHttpsUrl } from '@/lib/urls'
import { useNow } from '@/lib/useNow'
import { liveBreakdownKinds } from '@/model/adapters/live'
import type { LiveBreakdownKind, LiveEventRow, LiveProjectState } from '@/model/live'
import { liveTrafficFilterCount } from '@/model/liveTrafficFilters'
import type { ViewEntry } from '@/model/views'
import { Eyebrow } from '@/ui/Eyebrow'
import { AnimatedLogomark } from '@/ui/icons/AnimatedLogomark'
import { ExternalLinkIcon } from '@/ui/icons/ExternalLinkIcon'
import { FilterIcon } from '@/ui/icons/FilterIcon'
import { WarningIcon } from '@/ui/icons/WarningIcon'
import { LiveDot } from '@/ui/LiveDot'
import { Pressable44 } from '@/ui/Pressable44'
import { StateView } from '@/ui/StateView'
import { SCREEN_CONTENT_TOP } from '@/ui/screenLayout'
import { createStyles, useColors } from '@/ui/theme'
import { iconSizes, layout, radii, type } from '@/ui/tokens'
import { useAppLayout } from '@/ui/useAppLayout'
import { useOverlayBack } from '@/ui/useOverlayBack'
import { bottomOffset, topOffset, useScreenInsets, useTabBottomOffset } from '@/ui/useScreenInsets'
import { type ScrollTitleState, useScrollTitle } from '@/ui/useScrollTitle'
import {
    trackLiveBreakdownChanged,
    trackLiveEventSheetOpened,
    trackLiveOpened,
    trackLiveOpenedInWeb,
} from './analytics'
import { useLiveFeed } from './hooks'
import { LiveActivityCard } from './LiveActivityCard'
import { LiveBreakdownCard } from './LiveBreakdownCard'
import { LiveActivitySwitch } from './LiveComparison'
import { EventDetails, LiveEventSheet } from './LiveEventSheet'
import { LiveEventsCard } from './LiveEventsCard'
import { LiveFilterButton, liveNativeFilterButton } from './LiveFilterButton'
import { LiveFilterSheet } from './LiveFilterSheet'
import { LiveMapCard } from './LiveMapCard'
import { LiveMobileMetrics } from './LiveMobileMetrics'
import { LiveNoTraffic } from './LiveNoTraffic'
import { LiveRankedTable } from './LiveRankedTable'
import { LiveStats } from './LiveStats'
import type { LiveStatus } from './liveController'
import { liveFilterValue } from './liveFilterLabels'
import { statusText } from './liveFormat'
import { useLivePreference } from './livePreference'

/** A pushed screen has no bottom bar, so the toast sits low. */
const TOAST_BOTTOM = 48
const LIVE_TAB_CONTENT_TOP = TABS_HEADER_BOTTOM + 4

export function LiveScreen({ from, chrome }: { from: ViewEntry; chrome: NavChrome }): ReactElement {
    const styles = useStyles()
    const { access, scope, identity } = useViewsContext()
    const internalUsersFilter = useInternalUsersFilter()
    const scrollTitle = useScrollTitle('Live')
    const back = useViewBack()
    const insets = useScreenInsets()
    const tabBottom = useTabBottomOffset()
    const toasts = useToasts()
    const [menuOpen, setMenuOpen] = useState(false)
    const allowed = access.state === 'ok'
    const { preference, trafficFilters } = useLivePreference()
    const filterCount = liveTrafficFilterCount(trafficFilters) + Number(preference !== 'all')
    const [filterProject, setFilterProject] = useState<string | null>(null)
    const openFilters = (): void => setFilterProject(identity)
    const tab = chrome === 'tab'
    // The tabs layout counts Home opens once per tab switch, because this focus effect also fires when a pushed screen,
    // Settings or the chat sheet closes over Home.
    useFocusEffect(
        useCallback(() => {
            if (chrome === 'stack') {
                trackLiveOpened({ from, chrome })
            }
        }, [from, chrome])
    )
    const webUrl = viewWebUrl(scope, '/web/live')
    let body: ReactElement
    if (allowed) {
        body = (
            <LiveBody
                key={`${identity}|${internalUsersFilter}`}
                chrome={chrome}
                scope={scope}
                scrollTitle={scrollTitle}
                toasts={toasts}
                internalUsersFilter={internalUsersFilter}
                filterCount={filterCount}
                openFilters={openFilters}
            />
        )
    } else if (tab) {
        body = (
            <View
                style={[styles.fill, { paddingTop: topOffset(insets, LIVE_TAB_CONTENT_TOP), paddingBottom: tabBottom }]}
            >
                <TabHeaderPublisher tab="live" status={null} />
                <ViewsReauthState access={access} />
            </View>
        )
    } else {
        body = <ViewsReauthState access={access} />
    }
    return (
        <ViewScreenFrame
            overlayHost={!tab}
            chrome={
                tab ? null : (
                    <ViewChrome
                        title={scrollTitle.title}
                        accessory={allowed ? <LiveFilterButton count={filterCount} onPress={openFilters} /> : null}
                        nativeAccessory={
                            allowed ? liveNativeFilterButton({ count: filterCount, onPress: openFilters }) : null
                        }
                        onBack={back}
                        onMore={allowed ? () => setMenuOpen(true) : undefined}
                    />
                )
            }
        >
            {body}
            {allowed && filterProject === identity ? <LiveFilterSheet onClose={() => setFilterProject(null)} /> : null}
            {tab ? null : (
                <HeaderMenu
                    visible={menuOpen}
                    onClose={() => setMenuOpen(false)}
                    testID="live-menu"
                    items={[
                        {
                            key: 'web',
                            label: 'Open on web',
                            Icon: ExternalLinkIcon,
                            disabled: !webUrl,
                            meta: webUrl ? null : 'Not in the demo',
                            onPress: () => {
                                const safe = webUrl ? safeHttpsUrl(webUrl) : undefined
                                if (safe) {
                                    trackLiveOpenedInWeb()
                                    Linking.openURL(safe).catch(() => undefined)
                                }
                            },
                        },
                    ]}
                />
            )}
            <ViewsToast toast={toasts.toast} onHide={toasts.hide} bottom={tab ? undefined : TOAST_BOTTOM} />
        </ViewScreenFrame>
    )
}

interface LiveBodyProps {
    chrome: NavChrome
    scope: ProjectScope | null
    scrollTitle: ScrollTitleState
    toasts: Toasts
    internalUsersFilter: boolean | undefined
    filterCount: number
    openFilters: () => void
}

function LiveBody({
    chrome,
    scope,
    scrollTitle,
    toasts,
    internalUsersFilter,
    filterCount,
    openFilters,
}: LiveBodyProps): ReactElement {
    const colors = useColors()
    const styles = useStyles()
    const insets = useScreenInsets()
    const tabBottom = useTabBottomOffset()
    const tab = chrome === 'tab'
    const scroll = useRef<ScrollViewInstance>(null)
    const { preference, trafficFilters, showFilterBanner, setShowFilterBanner } = useLivePreference()
    const filterSummary = [
        preference === 'web' ? 'Web' : preference === 'mobile' ? 'Mobile' : '',
        trafficFilters.hostname,
        liveFilterValue('pathPrefix', trafficFilters),
        trafficFilters.channelType,
        trafficFilters.referringDomain === '$direct'
            ? 'Direct entry'
            : trafficFilters.referringDomain && `Entry from ${trafficFilters.referringDomain}`,
        liveFilterValue('countryCode', trafficFilters),
        trafficFilters.deviceType && `${trafficFilters.deviceType} devices`,
        trafficFilters.excludeBots && 'Bots excluded',
    ]
        .filter(Boolean)
        .join(' · ')
    const previousFilters = useRef({ preference, trafficFilters })
    useEffect(() => {
        if (
            preference !== previousFilters.current.preference ||
            trafficFilters !== previousFilters.current.trafficFilters
        ) {
            setSheetOpen(false)
            setInspection(null)
            previousFilters.current = { preference, trafficFilters }
            scroll.current?.scrollTo({ y: 0, animated: false })
        }
    }, [preference, trafficFilters])
    const feed = useLiveFeed(
        (kind) => {
            if (kind === 'refresh_failed') {
                toasts.show("Couldn't update live data. Retrying…")
            }
        },
        internalUsersFilter ?? false,
        internalUsersFilter !== undefined
    )
    const { paired, paneAxis, paneGap, inboxExtent } = useAppLayout()
    const wide = paired && paneAxis === 'row'
    const [breakdown, setBreakdown] = useState<LiveBreakdownKind>('devices')
    const [sheetOpen, setSheetOpen] = useState(false)
    const [inspection, setInspection] = useState<{ event: LiveEventRow; events: LiveEventRow[] } | null>(null)
    const sheetEvent = inspection?.event ?? null
    useOverlayBack(wide && sheetOpen, () => setSheetOpen(false))
    const { snapshot, state } = feed
    const detectedAudience = snapshot.profile?.kind ?? (state === 'app_only' ? 'mobile' : 'unknown')
    const audience =
        snapshot.profile && snapshot.profile.kind !== 'unknown'
            ? snapshot.profile.kind
            : state === 'app_only'
              ? 'mobile'
              : 'web'
    const mobile = audience === 'mobile'
    const mixed = audience === 'mixed'
    const hasMobile = mobile || mixed
    const contentTop = topOffset(insets, tab ? LIVE_TAB_CONTENT_TOP : SCREEN_CONTENT_TOP)
    const contentBottom = tab ? tabBottom : bottomOffset(insets, 48)

    const openEvent = useCallback(
        (event: LiveEventRow) => {
            trackLiveEventSheetOpened({ kind: event.kind })
            setInspection({ event, events: sheetOpen && inspection ? inspection.events : (snapshot.events ?? [event]) })
            setSheetOpen(true)
        },
        [sheetOpen, inspection, snapshot.events]
    )
    const changeBreakdown = (kind: LiveBreakdownKind): void => {
        trackLiveBreakdownChanged({ breakdown: kind })
        setBreakdown(kind)
    }

    const nothingYet = [
        snapshot.activity,
        snapshot.topPages,
        snapshot.topScreens,
        snapshot.topReferrers,
        snapshot.devices,
        snapshot.browsers,
        snapshot.platforms,
        snapshot.countries,
        snapshot.world,
        snapshot.events,
        snapshot.usersOnline,
        snapshot.mobileMetrics,
    ].every((part) => part == null)
    let content: ReactElement
    if (feed.loadFailed && !feed.reading) {
        content = (
            <StateView
                icon={<WarningIcon size={iconSizes.empty} color={colors.tertiary} />}
                title="Couldn't load live data"
                message="Check your connection and try again."
                actionLabel="Try again"
                onAction={feed.retry}
                testID="live-error"
            />
        )
    } else if (state === 'quiet' || state === 'not_set_up') {
        content = (
            <LiveNoTraffic
                state={state}
                scope={scope}
                mobile={mobile}
                onEditFilters={filterCount ? openFilters : undefined}
            />
        )
    } else if (nothingYet) {
        content = (
            <View testID="live-loading">
                <ViewSkeleton cards={3} />
            </View>
        )
    } else {
        const activity = snapshot.activity
        // A failed top-list query retains rows that may differ from the current project's activity.
        const appOnly = mobile || state === 'app_only'
        const screens = mobile || snapshot.topPagesMode === 'screens'
        const kinds: LiveBreakdownKind[] = mobile
            ? ['platforms', 'countries']
            : mixed
              ? ['platforms', ...liveBreakdownKinds(snapshot)]
              : liveBreakdownKinds(snapshot)
        const shownBreakdown = kinds.includes(breakdown) ? breakdown : kinds[0]
        const eventsCard = (
            <LiveEventsCard
                events={wide ? (snapshot.events?.slice(0, 4) ?? null) : snapshot.events}
                onOpen={openEvent}
                screenActive={feed.screenActive}
                audience={hasMobile ? (mixed ? 'mixed' : 'mobile') : 'web'}
            />
        )
        const activityChart =
            preference === 'all' && mixed && internalUsersFilter !== undefined ? (
                <LiveActivitySwitch
                    activity={activity}
                    paused={feed.paused || sheetOpen}
                    filterTestAccounts={internalUsersFilter}
                />
            ) : (
                <LiveActivityCard activity={activity} audience={hasMobile ? (mixed ? 'mixed' : 'mobile') : 'web'} />
            )
        content = (
            <View style={styles.cards}>
                <View style={[styles.cards, wide && styles.columns, wide && paneGap > 0 && { gap: paneGap }]}>
                    <View
                        style={[
                            styles.cards,
                            wide && (paneGap > 0 ? { width: inboxExtent - layout.inboxGutter } : styles.primary),
                        ]}
                    >
                        <LiveStats
                            online={feed.status === 'live'}
                            usersOnline={feed.usersOnline}
                            uniqueVisitors={activity?.uniqueVisitors ?? null}
                            pageviews={activity?.pageviews ?? null}
                            onAbout={(text) => toasts.show(text)}
                            audience={hasMobile ? (mixed ? 'mixed' : 'mobile') : 'web'}
                            metrics={
                                mobile
                                    ? [
                                          {
                                              key: 'users-online',
                                              label: 'Users online',
                                              value: feed.usersOnline,
                                              about: 'Users active right now.',
                                          },
                                          {
                                              key: 'active-users',
                                              label: 'Active users',
                                              value: activity?.uniqueVisitors ?? null,
                                              about: 'Unique users in the last 30 minutes.',
                                          },
                                          {
                                              key: 'screenviews',
                                              label: 'Screen views',
                                              value: activity?.screenviews ?? null,
                                              about: 'Screens viewed in the last 30 minutes.',
                                          },
                                      ]
                                    : undefined
                            }
                        />

                        {activityChart}
                        {wide && eventsCard}
                        {/* Keyed by form, so a switch between pages and screens redraws the rows instead of sliding them. */}
                        {screens ? (
                            <LiveRankedTable
                                key="screens"
                                title="Top screens (last 30 minutes)"
                                columnLabel="Screen"
                                rows={snapshot.topScreens ?? snapshot.topPages}
                                emptyText="No screen views recorded in the last 30 minutes"
                                version={feed.updatedAt}
                                testID="live-top-screens"
                            />
                        ) : (
                            <LiveRankedTable
                                key="pages"
                                title="Top pages (last 30 minutes)"
                                columnLabel="Path"
                                rows={snapshot.topPages}
                                emptyText="No pageviews recorded in the last 30 minutes"
                                mono
                                version={feed.updatedAt}
                                testID="live-top-pages"
                            />
                        )}
                    </View>
                    <View style={[styles.cards, wide && styles.secondary]}>
                        {hasMobile ? (
                            <LiveMobileMetrics metrics={snapshot.mobileMetrics} onAbout={toasts.show} />
                        ) : null}
                        {mixed && !screens ? (
                            <LiveRankedTable
                                title="Top screens (last 30 minutes)"
                                columnLabel="Screen"
                                rows={snapshot.topScreens ?? null}
                                emptyText="No screen views recorded in the last 30 minutes"
                                version={feed.updatedAt}
                                testID="live-top-screens"
                            />
                        ) : null}
                        {appOnly ? null : (
                            <LiveRankedTable
                                title="Top referrers (last 30 minutes)"
                                columnLabel="Referrer"
                                rows={snapshot.topReferrers}
                                emptyText="No referrer data in the last 30 minutes"
                                mono
                                version={feed.updatedAt}
                                testID="live-top-referrers"
                            />
                        )}
                        {shownBreakdown ? (
                            <LiveBreakdownCard
                                kinds={kinds}
                                kind={shownBreakdown}
                                breakdown={snapshot[shownBreakdown] ?? null}
                                onChange={changeBreakdown}
                            />
                        ) : null}
                    </View>
                </View>
                {snapshot.world?.countries.length === 0 ? null : (
                    <LiveMapCard
                        world={snapshot.world}
                        paused={feed.paused}
                        users={hasMobile}
                        mobileOnly={mobile}
                        webOnly={detectedAudience === 'web'}
                        filterTestAccounts={internalUsersFilter}
                        trafficFilters={trafficFilters}
                    />
                )}
                {!wide && eventsCard}
            </View>
        )
    }

    return (
        <View style={styles.fill}>
            {tab ? (
                <TabHeaderPublisher
                    tab="live"
                    status={feed.status === 'reconnecting' ? 'Reconnecting…' : null}
                    scrollToTop={() => scroll.current?.scrollTo({ y: 0, animated: true })}
                    refreshing={feed.reading && feed.screenActive}
                    filter={{ active: filterCount > 0, count: filterCount, onPress: openFilters }}
                />
            ) : null}
            <ScrollView
                accessibilityElementsHidden={wide && sheetOpen}
                importantForAccessibility={wide && sheetOpen ? 'no-hide-descendants' : 'auto'}
                ref={scroll}
                contentContainerStyle={[styles.content, { paddingTop: contentTop, paddingBottom: contentBottom }]}
                onScroll={scrollTitle.onScroll}
                scrollEventThrottle={16}
                refreshControl={
                    <RefreshControl
                        refreshing={false}
                        onRefresh={feed.pull}
                        tintColor="transparent"
                        style={styles.refreshControl}
                        // Android's native indicator ignores transparency, so keep it above the visible scroll area.
                        progressViewOffset={Platform.OS === 'android' ? -1000 : contentTop}
                    />
                }
                testID="live-scroll"
            >
                {/* On a tab the shared tabs header draws the title. */}
                {tab ? null : (
                    <LiveTitle
                        status={feed.status}
                        refreshing={feed.reading && feed.screenActive}
                        state={state}
                        screenActive={feed.screenActive}
                        updatedAt={feed.updatedAt}
                        onTitleLayout={scrollTitle.onTitleLayout}
                        audience={detectedAudience}
                    />
                )}
                {showFilterBanner && filterSummary ? (
                    <View style={styles.filterBanner}>
                        <Pressable44
                            onPress={openFilters}
                            accessibilityLabel={`Edit Live filters. ${filterSummary}`}
                            style={styles.filterSummary}
                            pressedBackground={colors.pressed}
                            hitSlop={0}
                            testID="live-filter-summary"
                        >
                            <FilterIcon size={16} color={colors.blue} />
                            <Text style={styles.filterSummaryText} numberOfLines={2}>
                                {filterSummary}
                            </Text>
                        </Pressable44>
                        <Pressable44
                            onPress={() => setShowFilterBanner(false)}
                            accessibilityLabel="Hide filter banner"
                            style={styles.hideFilterBanner}
                            pressedBackground={colors.pressed}
                            hitSlop={0}
                            testID="live-filter-hide-banner"
                        >
                            <Text style={styles.hideFilterBannerText}>Hide</Text>
                        </Pressable44>
                    </View>
                ) : null}
                {content}
            </ScrollView>
            {wide && sheetOpen && sheetEvent ? (
                <View
                    accessibilityViewIsModal
                    style={[
                        styles.inspector,
                        { paddingTop: contentTop, paddingBottom: contentBottom, gap: paneGap || 12 },
                    ]}
                    testID="live-event-inspector"
                >
                    <ScrollView style={{ flexGrow: 0, width: inboxExtent - layout.inboxGutter }}>
                        <LiveEventsCard
                            events={inspection?.events ?? null}
                            onOpen={openEvent}
                            selectedId={sheetEvent.id}
                            screenActive={feed.screenActive}
                            audience={audience}
                        />
                    </ScrollView>
                    <EventDetails
                        key={sheetEvent.id}
                        expanded
                        active={feed.screenActive}
                        event={sheetEvent}
                        recentEvents={inspection?.events}
                        scope={scope}
                        onClose={() => setSheetOpen(false)}
                        onNotice={toasts.show}
                    />
                </View>
            ) : null}
            <LiveEventSheet
                recentEvents={inspection?.events}
                visible={!wide && sheetOpen}
                screenActive={feed.screenActive}
                event={sheetEvent}
                scope={scope}
                onClose={() => setSheetOpen(false)}
                onNotice={toasts.show}
            />
        </View>
    )
}

interface LiveTitleProps {
    audience: 'web' | 'mobile' | 'mixed' | 'unknown'
    status: LiveStatus
    refreshing: boolean
    state: LiveProjectState | null
    screenActive: boolean
    updatedAt: number | null
    onTitleLayout: ScrollTitleState['onTitleLayout']
}

/** The pushed screen's title block. */
function LiveTitle({
    audience,
    status,
    refreshing,
    state,
    screenActive,
    updatedAt,
    onTitleLayout,
}: LiveTitleProps): ReactElement {
    const styles = useStyles()
    const on = status === 'live' && state !== 'quiet' && state !== 'not_set_up'
    return (
        <View style={styles.titleBlock}>
            <View onLayout={onTitleLayout}>
                <Eyebrow>
                    {audience === 'mobile'
                        ? 'Mobile analytics'
                        : audience === 'mixed'
                          ? 'Web + mobile analytics'
                          : audience === 'unknown'
                            ? 'Activity analytics'
                            : 'Web analytics'}
                </Eyebrow>
                <View style={styles.titleRow}>
                    <View style={styles.titleText}>
                        <View accessible accessibilityLabel="Live data" accessibilityState={{ busy: refreshing }}>
                            <AnimatedLogomark height={18} animate={refreshing} />
                        </View>
                        <Text style={styles.title} accessibilityRole="header">
                            Live
                        </Text>
                        <LiveDot on={on} animate={screenActive} />
                    </View>
                </View>
            </View>
            <LiveStatusLine status={status} state={state} screenActive={screenActive} updatedAt={updatedAt} />
        </View>
    )
}

interface LiveStatusLineProps {
    status: LiveStatus
    state: LiveProjectState | null
    screenActive: boolean
    updatedAt: number | null
}

/** Its own component, so the one-second clock re-renders only this line. */
function LiveStatusLine({ status, state, screenActive, updatedAt }: LiveStatusLineProps): ReactElement {
    const styles = useStyles()
    const ticking = screenActive && status === 'live' && state !== 'quiet' && state !== 'not_set_up'
    const now = useNow(ticking ? 1000 : null).getTime()
    return (
        <Text style={styles.status} accessibilityLiveRegion="polite" testID="live-status">
            {statusText(status, updatedAt, now, state)}
        </Text>
    )
}

const useStyles = createStyles(({ colors }) => ({
    columns: { flexDirection: 'row', alignItems: 'flex-start' },
    primary: { flex: 1.25, minWidth: 0 },
    secondary: { flex: 1, minWidth: 0 },
    inspector: {
        position: 'absolute',
        top: 0,
        left: 0,
        right: 0,
        bottom: 0,
        flexDirection: 'row',
        backgroundColor: colors.background,
        paddingHorizontal: layout.inboxGutter,
    },
    fill: {
        flex: 1,
    },
    content: {
        paddingHorizontal: layout.inboxGutter,
    },
    filterBanner: {
        flexDirection: 'row',
        marginBottom: 10,
        borderRadius: radii.card,
        backgroundColor: colors.blueHighlight,
        overflow: 'hidden',
    },
    filterSummary: {
        flex: 1,
        flexDirection: 'row',
        alignItems: 'center',
        gap: 8,
        minHeight: 44,
        paddingLeft: 12,
        paddingVertical: 8,
    },
    filterSummaryText: { ...type.metaSmall, color: colors.ink, flex: 1 },
    hideFilterBanner: { minWidth: 44, paddingHorizontal: 12, alignItems: 'center', justifyContent: 'center' },
    hideFilterBannerText: { ...type.buttonSmall, color: colors.blue },
    refreshControl: {
        opacity: 0,
    },
    cards: {
        gap: 12,
    },
    titleBlock: {
        paddingHorizontal: 6,
        marginBottom: 16,
    },
    titleRow: {
        flexDirection: 'row',
        alignItems: 'center',
        justifyContent: 'space-between',
        gap: 12,
        marginTop: 4,
    },
    titleText: {
        flexDirection: 'row',
        alignItems: 'center',
        gap: 10,
    },
    title: {
        ...type.screenTitle,
        fontSize: 26,
        lineHeight: 34,
        color: colors.ink,
    },
    status: {
        ...type.meta,
        lineHeight: 18,
        minHeight: 18,
        color: colors.tertiary,
        fontVariant: ['tabular-nums'],
    },
}))
