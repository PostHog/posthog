import { BindLogic, useActions, useValues } from 'kea'
import { useCallback, useEffect, useRef, useState } from 'react'

import { LemonCollapse, LemonDivider } from '@posthog/lemon-ui'

import { TZLabelProps } from 'lib/components/TZLabel'
import { traceDialogOpenLogic } from 'lib/components/ViewTraceButton/traceDialogOpenLogic'
import { useApmMobileLayout } from 'lib/hooks/useApmMobileLayout'
import { useKeyboardHotkeys } from 'lib/hooks/useKeyboardHotkeys'
import { cn } from 'lib/utils/css-classes'

import { UniversalFiltersGroup } from '~/types'

import { LogsGroupByResults } from 'products/logs/frontend/components/LogsGroupBy/LogsGroupByResults'
import { LogsMetricRuleQuickCreateModal } from 'products/logs/frontend/components/LogsMetricRules/LogsMetricRuleQuickCreateModal'
import { LogsPatterns } from 'products/logs/frontend/components/LogsPatterns/LogsPatterns'
import { logsViewerConfigLogic } from 'products/logs/frontend/components/LogsViewer/config/logsViewerConfigLogic'
import { LogsViewerFilters, LogsViewerScope } from 'products/logs/frontend/components/LogsViewer/config/types'
import { logsViewerDataLogic } from 'products/logs/frontend/components/LogsViewer/data/logsViewerDataLogic'
import { LogsFacetRail } from 'products/logs/frontend/components/LogsViewer/FacetRail/LogsFacetRail'
import { LogsQueryBar } from 'products/logs/frontend/components/LogsViewer/Filters/LogsFilterBar/LogsQueryBar'
import { logsFilterHistoryLogic } from 'products/logs/frontend/components/LogsViewer/Filters/logsFilterHistoryLogic'
import { logsViewerFiltersLogic } from 'products/logs/frontend/components/LogsViewer/Filters/logsViewerFiltersLogic'
import { logsExportLogic } from 'products/logs/frontend/components/LogsViewer/logsExportLogic'
import { QueryFailedOverlay } from 'products/logs/frontend/components/QueryFailedOverlay'
import { VirtualizedLogsList } from 'products/logs/frontend/components/VirtualizedLogsList/VirtualizedLogsList'
import { virtualizedLogsListLogic } from 'products/logs/frontend/components/VirtualizedLogsList/virtualizedLogsListLogic'

import { LogDetailsModal } from './LogDetailsModal'
import { logDetailsModalLogic } from './LogDetailsModal/logDetailsModalLogic'
import { LogsDisplayBar } from './LogsDisplayBar'
import { logsViewerLogic } from './logsViewerLogic'
import { LogsSparkline } from './LogsViewerSparkline'
import type { LogsViewerSparklineProps } from './LogsViewerSparkline'

const SCROLL_INTERVAL_MS = 16 // ~60fps
const SCROLL_AMOUNT_PX = 8

export interface LogsViewerProps {
    id: string
    showFullScreenButton?: boolean
    showSavedViewsButton?: boolean
    initialFilters?: Partial<LogsViewerFilters>
    // Filters enforced by the embedding scene. Merged into the user-editable filterGroup
    // and rendered without an X so users can't accidentally drop the scope.
    pinnedFilters?: UniversalFiltersGroup
    // Scope all logs and sparkline queries to this person (uuid or numeric id). Expanded
    // server-side to the person's distinct ids and matched against the team's configured
    // distinct-id log attributes — unlike a pinned distinct-ids filter, not capped by how
    // many ids the person page happened to load.
    personId?: string
    sessionId?: string
    // Seed the facet/filter rail as collapsed on first mount for this id. Persisted per id,
    // so a user who expands it keeps that choice; the "Show filters" toggle still re-expands.
    defaultFacetRailCollapsed?: boolean
    // Same, for the volume chart. Panels embedded in a short pane start without it.
    defaultSparklineCollapsed?: boolean
    // A panel embedded under other keyboard controls leaves focus where it is.
    autoFocusSearch?: boolean
    keyboardShortcutsEnabled?: boolean
}

export function LogsViewer({
    id,
    showFullScreenButton = true,
    showSavedViewsButton = false,
    initialFilters,
    pinnedFilters,
    personId,
    sessionId,
    defaultFacetRailCollapsed,
    defaultSparklineCollapsed,
    autoFocusSearch = true,
    keyboardShortcutsEnabled = true,
}: LogsViewerProps): JSX.Element {
    return (
        <BindLogic logic={logsViewerFiltersLogic} props={{ id, initialFilters, pinnedFilters, personId, sessionId }}>
            <BindLogic
                logic={logsViewerConfigLogic}
                props={{ id, defaultFacetRailCollapsed, defaultSparklineCollapsed }}
            >
                <BindLogic logic={logsViewerDataLogic} props={{ id }}>
                    <BindLogic logic={logDetailsModalLogic} props={{ id }}>
                        <BindLogic logic={logsViewerLogic} props={{ id }}>
                            <BindLogic logic={logsExportLogic} props={{ id }}>
                                <BindLogic logic={logsFilterHistoryLogic} props={{ id }}>
                                    <LogsViewerContent
                                        showFullScreenButton={showFullScreenButton}
                                        showSavedViewsButton={showSavedViewsButton}
                                        autoFocusSearch={autoFocusSearch}
                                        keyboardShortcutsEnabled={keyboardShortcutsEnabled}
                                        scope={{ initialFilters, pinnedFilters, personId, sessionId }}
                                    />
                                </BindLogic>
                            </BindLogic>
                        </BindLogic>
                    </BindLogic>
                </BindLogic>
            </BindLogic>
        </BindLogic>
    )
}

/** `visibleRowDateRange` changes on every scroll tick, so it is subscribed here rather than in
 *  `LogsViewerContent`, where it would re-render the row list and facet rail on each one.
 *  `LogsSparkline` stays prop-driven so it can render in a story without the keyed logic. */
function ConnectedLogsSparkline(props: Omit<LogsViewerSparklineProps, 'visibleRowDateRange'>): JSX.Element | null {
    const { visibleRowDateRange } = useValues(logsViewerLogic)
    return <LogsSparkline {...props} visibleRowDateRange={visibleRowDateRange} />
}

function LogsViewerContent({
    showFullScreenButton,
    showSavedViewsButton,
    autoFocusSearch,
    keyboardShortcutsEnabled,
    scope,
}: {
    showFullScreenButton: boolean
    showSavedViewsButton: boolean
    autoFocusSearch: boolean
    keyboardShortcutsEnabled: boolean
    scope: LogsViewerScope
}): JSX.Element {
    const {
        id,
        wrapBody,
        prettifyJson,
        pinnedLogsArray,
        isFocused,
        cursorIndex,
        cursorLogId,
        timezone,
        isSelectionActive,
        keyboardNavEnabled,
        isLogDetailsOpen,
    } = useValues(logsViewerLogic)
    const {
        moveCursorDown,
        moveCursorUp,
        openLogDetails,
        closeLogDetails,
        resetCursor,
        toggleSelectLog,
        clearSelection,
        togglePrettifyLog,
    } = useActions(logsViewerLogic)
    const mobileLayout = useApmMobileLayout()
    const [mobileSparklineCollapsed, setMobileSparklineCollapsed] = useState(true)
    const { orderBy, sparklineCollapsed, facetRailCollapsed, viewMode } = useValues(logsViewerConfigLogic)
    const { isOpen: isTraceDialogOpen } = useValues(traceDialogOpenLogic)
    const { setOrderBy, toggleSparklineCollapsed } = useActions(logsViewerConfigLogic)
    const {
        logsLoading,
        logsError,
        parsedLogs,
        newLogUuids,
        sparklineData,
        sparklineLoading,
        sparklineError,
        sparklineIncompleteBarIndices,
        hasMoreLogsToLoad,
        totalLogsMatchingFilters,
    } = useValues(logsViewerDataLogic)
    const { refreshQuery, fetchNextLogsPage, fetchLogs, fetchSparkline } = useActions(logsViewerDataLogic)
    const { setDateRange, zoomDateRange } = useActions(logsViewerFiltersLogic)
    const { cellScrollLefts } = useValues(virtualizedLogsListLogic({ id }))
    const { setCellScrollLeft } = useActions(virtualizedLogsListLogic({ id }))
    const messageScrollLeft = cellScrollLefts['message'] ?? 0
    const scrollLeftRef = useRef(messageScrollLeft)
    scrollLeftRef.current = messageScrollLeft

    const scrollIntervalRef = useRef<number | null>(null)

    const scrollMessage = useCallback(
        (direction: 'left' | 'right'): void => {
            const newScrollLeft =
                direction === 'left'
                    ? Math.max(0, scrollLeftRef.current - SCROLL_AMOUNT_PX)
                    : scrollLeftRef.current + SCROLL_AMOUNT_PX
            scrollLeftRef.current = newScrollLeft
            setCellScrollLeft('message', newScrollLeft)
        },
        [setCellScrollLeft]
    )

    const startScrolling = useCallback(
        (direction: 'left' | 'right'): void => {
            if (scrollIntervalRef.current !== null) {
                return // Already scrolling
            }
            scrollMessage(direction)
            scrollIntervalRef.current = window.setInterval(() => {
                scrollMessage(direction)
            }, SCROLL_INTERVAL_MS)
        },
        [scrollMessage]
    )

    const stopScrolling = useCallback((): void => {
        if (scrollIntervalRef.current) {
            clearInterval(scrollIntervalRef.current)
            scrollIntervalRef.current = null
        }
    }, [])

    // Handle keyboard scroll with keydown/keyup for smooth 60fps scrolling
    useEffect(() => {
        if (!keyboardShortcutsEnabled || !isFocused || wrapBody || isTraceDialogOpen) {
            return
        }

        const handleKeyDown = (e: KeyboardEvent): void => {
            if (e.repeat) {
                return // Ignore OS key repeat, we have our own interval
            }
            if (e.key === 'ArrowLeft' || e.key === 'h') {
                e.preventDefault()
                startScrolling('left')
            } else if (e.key === 'ArrowRight' || e.key === 'l') {
                e.preventDefault()
                startScrolling('right')
            }
        }

        const handleKeyUp = (e: KeyboardEvent): void => {
            if (e.key === 'ArrowLeft' || e.key === 'h' || e.key === 'ArrowRight' || e.key === 'l') {
                stopScrolling()
            }
        }

        window.addEventListener('keydown', handleKeyDown)
        window.addEventListener('keyup', handleKeyUp)

        return () => {
            window.removeEventListener('keydown', handleKeyDown)
            window.removeEventListener('keyup', handleKeyUp)
            stopScrolling()
        }
    }, [keyboardShortcutsEnabled, isFocused, wrapBody, isTraceDialogOpen, startScrolling, stopScrolling])

    const tzLabelFormat: Pick<TZLabelProps, 'formatDate' | 'formatTime' | 'displayTimezone'> = {
        formatDate: 'YYYY-MM-DD',
        formatTime: 'HH:mm:ss.SSS',
        displayTimezone: timezone,
    }

    const handleMoveDown = useCallback(
        (e: KeyboardEvent): void => {
            moveCursorDown(e.shiftKey)
        },
        [moveCursorDown]
    )

    const handleMoveUp = useCallback(
        (e: KeyboardEvent): void => {
            moveCursorUp(e.shiftKey)
        },
        [moveCursorUp]
    )

    // The trace dialog opens over the viewer, so the viewer's keys stop while it is open.
    const listKeysEnabled = keyboardShortcutsEnabled && keyboardNavEnabled && !isTraceDialogOpen
    const focusedListKeysEnabled = keyboardShortcutsEnabled && isFocused && !isTraceDialogOpen

    useKeyboardHotkeys(
        {
            arrowdown: { action: handleMoveDown, disabled: !listKeysEnabled, allowRepeat: true },
            j: { action: handleMoveDown, disabled: !listKeysEnabled, allowRepeat: true },
            arrowup: { action: handleMoveUp, disabled: !listKeysEnabled, allowRepeat: true },
            k: { action: handleMoveUp, disabled: !listKeysEnabled, allowRepeat: true },
            // arrowleft, arrowright, h, l handled by native keydown/keyup for smooth 60fps scrolling
            enter: {
                action: () => {
                    if (cursorIndex !== null && parsedLogs[cursorIndex]) {
                        openLogDetails(parsedLogs[cursorIndex])
                    }
                },
                disabled: !listKeysEnabled,
            },
            r: {
                action: () => {
                    if (!logsLoading) {
                        resetCursor()
                        refreshQuery()
                    }
                },
                disabled: !focusedListKeysEnabled,
            },
            space: {
                action: (e: KeyboardEvent) => {
                    e.preventDefault()
                    if (cursorLogId) {
                        toggleSelectLog(cursorLogId)
                    }
                },
                disabled: !focusedListKeysEnabled,
            },
            escape: {
                action: () => {
                    if (isLogDetailsOpen) {
                        closeLogDetails()
                    } else if (isSelectionActive) {
                        clearSelection()
                    }
                },
                disabled: !listKeysEnabled,
            },
            p: {
                action: () => {
                    if (cursorLogId) {
                        togglePrettifyLog(cursorLogId)
                    }
                },
                disabled: !focusedListKeysEnabled,
            },
        },
        [
            keyboardShortcutsEnabled,
            isFocused,
            keyboardNavEnabled,
            isTraceDialogOpen,
            isLogDetailsOpen,
            cursorIndex,
            parsedLogs,
            openLogDetails,
            closeLogDetails,
            refreshQuery,
            logsLoading,
            resetCursor,
            moveCursorDown,
            moveCursorUp,
            toggleSelectLog,
            isSelectionActive,
            clearSelection,
            togglePrettifyLog,
        ]
    )

    const sparklineSection = (
        <>
            <ConnectedLogsSparkline
                sparklineData={sparklineData}
                sparklineLoading={sparklineLoading}
                sparklineError={sparklineError}
                onRetry={() => fetchSparkline()}
                onDateRangeChange={setDateRange}
                displayTimezone={timezone}
                collapsed={mobileLayout ? mobileSparklineCollapsed : sparklineCollapsed}
                onToggleCollapse={
                    mobileLayout
                        ? () => setMobileSparklineCollapsed((collapsed) => !collapsed)
                        : toggleSparklineCollapsed
                }
                incompleteBarIndices={sparklineIncompleteBarIndices}
            />
            {/* A plain divider: the viewer also renders in panes that have no scene padding to bleed into. */}
            <LemonDivider className="my-0" />
        </>
    )

    const displayBarProps = {
        id,
        totalLogsCount: sparklineLoading ? undefined : totalLogsMatchingFilters,
    }

    const logList = (
        <>
            {pinnedLogsArray.length > 0 && (
                <VirtualizedLogsList
                    dataSource={pinnedLogsArray}
                    loading={false}
                    wrapBody={wrapBody}
                    prettifyJson={prettifyJson}
                    tzLabelFormat={tzLabelFormat}
                    fixedHeight={250}
                    disableInfiniteScroll
                    disableCursor
                    orderBy={orderBy}
                    onChangeOrderBy={(newOrderBy) => setOrderBy(newOrderBy, 'header')}
                />
            )}

            <div className={cn('relative flex flex-col flex-1', mobileLayout ? 'min-h-80' : 'min-h-0')}>
                <VirtualizedLogsList
                    dataSource={parsedLogs}
                    newLogUuids={newLogUuids}
                    loading={logsLoading}
                    wrapBody={wrapBody}
                    prettifyJson={prettifyJson}
                    tzLabelFormat={tzLabelFormat}
                    showPinnedWithOpacity
                    hasMoreLogsToLoad={hasMoreLogsToLoad}
                    onLoadMore={fetchNextLogsPage}
                    onExpandTimeRange={() => zoomDateRange(2)}
                    orderBy={orderBy}
                    onChangeOrderBy={(newOrderBy) => setOrderBy(newOrderBy, 'header')}
                />
                <QueryFailedOverlay
                    error={logsError}
                    title="Couldn't load logs"
                    onRetry={() => fetchLogs('refresh')}
                    className="rounded border bg-bg-light"
                />
            </div>
        </>
    )

    // Patterns and Group are modes of the Viewer, not separate tabs: they swap only the results
    // region and reuse the same filter bar / FacetRail / date range (shared via
    // logsViewerFiltersLogic). Each is reachable only in its viewMode, so its query stays down
    // otherwise.
    const inPatternsMode = viewMode === 'patterns'
    const inGroupByMode = viewMode === 'group'
    const resultsRegion = inPatternsMode ? (
        <LogsPatterns id={id} />
    ) : inGroupByMode ? (
        <LogsGroupByResults id={id} />
    ) : (
        logList
    )

    // Both layouts share the same results column; only the results bar above it differs (the facet-rail
    // layout adds the rail toggle). The bar owns the Logs⇄Patterns switch and hides its Logs-only tools
    // in Patterns mode, so it renders in both modes — keeping the frame (toggle, count) persistent.
    const resultsColumn = (bar: JSX.Element): JSX.Element => (
        <>
            {bar}
            {resultsRegion}
        </>
    )

    // Three-tier layout: query bar (ask a question) above the sparkline, the sparkline, then a
    // row of [facet rail | display bar (operate on the data) + the log lists].
    return (
        <div className="@container/facet-rail-host flex flex-col gap-2 h-full" data-attr="logs-viewer">
            <LogsQueryBar
                showSavedViewsButton={showSavedViewsButton}
                showFullScreenButton={showFullScreenButton}
                autoFocusSearch={autoFocusSearch}
                scope={scope}
            />
            {sparklineSection}
            {/* Stacked under the rail, a short scene squeezes the log list to zero height, so the row keeps a
                fixed minimum and the scene scrolls. Not min-h-fit: the list sizes itself to its container. */}
            <div
                className={cn(
                    'flex gap-2 flex-1 min-h-0',
                    mobileLayout
                        ? 'flex-col'
                        : 'flex-row @max-[48rem]/facet-rail-host:flex-col @max-[48rem]/facet-rail-host:min-h-[36rem]'
                )}
            >
                {mobileLayout ? (
                    <LemonCollapse
                        panels={[
                            {
                                key: 'filters',
                                header: 'Filters',
                                dataAttr: 'logs-mobile-filters',
                                content: <LogsFacetRail id={id} stacked />,
                            },
                        ]}
                    />
                ) : (
                    !facetRailCollapsed && <LogsFacetRail id={id} />
                )}
                <div className="flex flex-col gap-2 flex-1 min-w-0 min-h-0">
                    {resultsColumn(<LogsDisplayBar {...displayBarProps} showFacetRailToggle={!mobileLayout} />)}
                </div>
            </div>
            <LogDetailsModal timezone={timezone} />
            <LogsMetricRuleQuickCreateModal />
        </div>
    )
}
