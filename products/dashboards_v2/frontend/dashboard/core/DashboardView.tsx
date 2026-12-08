import './DashboardView.css'

import clsx from 'clsx'
import posthog from 'posthog-js'
import {
    type ReactNode,
    type RefObject,
    useCallback,
    useEffect,
    useLayoutEffect,
    useMemo,
    useRef,
    useState,
} from 'react'
import { useContainerWidth } from 'react-grid-layout'

import * as ideaPng from '@posthog/brand/hoggies/png/idea'
import { Button, Empty, EmptyContent, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from '@posthog/quill'
import { ChartHoverSync } from '@posthog/quill-charts'

import { pngHoggie } from 'lib/brand/hoggies'
import { getJSHeapMemory } from 'lib/utils/dom'

import { AnnotationsContext, useAnnotationsContext } from '../../annotations/annotationsContext'
import { FilterBar } from '../../filters/bar/FilterBar'
import {
    type ActiveFilters,
    FilterControlsContext,
    FiltersContext,
    appliedFilters,
    filterValue,
    validFilterValues,
    withDefaultValues,
    withLockedValues,
} from '../../filters/filtersContext'
import { presetFilters } from '../../filters/presets/filterPresets'
import { TIME_FILTER_TYPE, defaultTime, parseTimeRange, pickableTimeFilterId } from '../../filters/time/timeFilterSpec'
import type { DropTarget } from '../../grid/drag/dropTargets'
import { GridDragContext, type GridDragState } from '../../grid/drag/gridDrag'
import { stackTiles } from '../../grid/layout/gridTiles'
import { CapturingTileContext, TileMountContext, createTileMountScheduler } from '../../grid/tileMounting'
import { AppearanceScope } from '../../panels/core/appearance'
import { ErrorBoundary } from '../../panels/core/ErrorBoundary'
import { PanelHostContext } from '../../panels/core/panelHostContext'
import { sizeOfPanels } from '../../panels/core/panelSpec'
import { AddTileMenu } from '../../tiles/menu/AddTileMenu'
import { TileEditor } from '../../tiles/TileEditor'
import { TileSlideshow } from '../../tiles/TileSlideshow'
import { LockFiltersDialog } from '../actions/LockFiltersDialog'
import { useDashboardImage } from '../actions/useDashboardImage'
import { useDashboardRefresh } from '../actions/useDashboardRefresh'
import { type Dashboard, GRID, activeGridTab, isBlankDashboard } from '../document/dashboardTypes'
import { allTiles, everyTile } from '../document/tileTree'
import { withFolds } from '../edits/dashboardEdits'
import { useUndoShortcut } from '../edits/useUndoShortcut'
import { type DashboardLoadTrigger, createDashboardTiming } from '../timing/dashboardTiming'
import {
    type DashboardAction,
    type DashboardController,
    type DashboardState,
    DashboardStateContext,
    type RefreshController,
} from './dashboardContext'
import { DashboardTabs } from './DashboardTabs'
import { DashboardTileGrid } from './DashboardTileGrid'
import { DashboardUnavailable } from './DashboardUnavailable'

const READ_ONLY = 'This dashboard is read-only'

/** The controller with what a host left out filled in, so the components never check for it. */
type StableController = Omit<
    DashboardController,
    'activeTabId' | 'disabledReasonFor' | 'onEdit' | 'onActiveTabChange'
> &
    Required<Pick<DashboardController, 'disabledReasonFor' | 'onEdit' | 'onActiveTabChange'>> & {
        activeTabId: string | null
    }

/**
 * Builds the controller from a host's props, so the host can pass inline event handlers and a new `history` or
 * `refresh` object on each render without re-rendering every tile. Functions that decide what renders
 * (`disabledReasonFor`, `tileActions`, `tilePlacementActions`, `dashboardActions`) are used as given, because a new one has to re-render.
 */
function useStableController(props: DashboardController): StableController {
    const latest = useRef(props)
    useLayoutEffect(() => {
        latest.current = props
    })

    const onEdit = useCallback<StableController['onEdit']>((edit, view) => latest.current.onEdit?.(edit, view), [])
    const [ownTabId, setOwnTabId] = useState(props.activeTabId ?? null)
    const activeTabId = props.onActiveTabChange ? (props.activeTabId ?? null) : ownTabId
    const onActiveTabChange = useCallback(
        (tabId: string) => (latest.current.onActiveTabChange ?? setOwnTabId)(tabId),
        []
    )
    const readOnly = !props.onEdit
    const hostReason = props.disabledReasonFor
    const disabledReasonFor = useMemo(
        () =>
            (action: DashboardAction): string | null =>
                readOnly ? READ_ONLY : (hostReason?.(action) ?? null),
        [readOnly, hostReason]
    )

    const hasHistory = !!props.history
    const canUndo = props.history?.canUndo ?? false
    const canRedo = props.history?.canRedo ?? false
    const history = useMemo(
        () =>
            hasHistory
                ? {
                      canUndo,
                      canRedo,
                      onUndo: () => latest.current.history?.onUndo(),
                      onRedo: () => latest.current.history?.onRedo(),
                  }
                : undefined,
        [hasHistory, canUndo, canRedo]
    )

    const hasRefresh = !!props.refresh
    const { initialInterval, refreshing } = props.refresh ?? {}
    // Compared by value, so a host can write the intervals inline.
    const intervalsKey = props.refresh?.intervals?.join(',')
    const refresh = useMemo<RefreshController | undefined>(
        () =>
            hasRefresh
                ? {
                      intervals: intervalsKey?.split(',').filter(Boolean).map(Number),
                      initialInterval,
                      refreshing,
                      onRefresh: () => latest.current.refresh?.onRefresh?.(),
                  }
                : undefined,
        [hasRefresh, intervalsKey, initialInterval, refreshing]
    )

    const { dashboard, panels, tileActions, tilePlacementActions, dashboardActions, filters } = props
    return useMemo(
        () => ({
            dashboard,
            activeTabId,
            panels,
            disabledReasonFor,
            onEdit,
            onActiveTabChange,
            tileActions,
            tilePlacementActions,
            dashboardActions,
            refresh,
            filters,
            history,
        }),
        [
            dashboard,
            activeTabId,
            panels,
            disabledReasonFor,
            onEdit,
            onActiveTabChange,
            tileActions,
            tilePlacementActions,
            dashboardActions,
            refresh,
            filters,
            history,
        ]
    )
}

// A stacked column is not the saved layout, so only dragging and resizing tiles in it is blocked.
const STACKED_REASON = 'Open this dashboard on a wider screen to arrange tiles'

export type DashboardViewProps = DashboardController & {
    /**
     * Where this dashboard is shown, such as `dashboard-v2-scene` or `apm`. Every load timing event carries it, so the
     * same primitives can be compared across products. Keep it stable: it is an analytics property value.
     */
    surface: string
    /** Rendered above the tabs, inside the dashboard, so it can use the dashboard's own controls. */
    header?: ReactNode
    /** The project's timezone, which charts draw their time axes in. Left out, it is the browser's. */
    timezone?: string
}

/** A whole dashboard: tabs and grid. Its own state is only what the screen and a drag in progress decide. */
export function DashboardView(props: DashboardViewProps): JSX.Element {
    return (
        <ErrorBoundary
            resetKey={props.dashboard}
            tag="dashboards-v2-dashboard"
            fallback={<DashboardFailed history={props.history} />}
        >
            <AppearanceScope themeId={props.dashboard.colorTheme}>
                <DashboardViewContent {...props} />
            </AppearanceScope>
        </ErrorBoundary>
    )
}

/** A bad edit is the likeliest cause, and the boundary tries again on the document an undo gives. */
function DashboardFailed({ history }: { history: DashboardController['history'] }): JSX.Element {
    return (
        <DashboardUnavailable
            problem="error"
            actions={
                history?.canUndo && (
                    <Button variant="outline" onClick={history.onUndo} data-attr="dashboard-v2-error-undo">
                        Undo last change
                    </Button>
                )
            }
        />
    )
}

const HedgehogIdea = pngHoggie(ideaPng)

function EmptyTab({ gridId, canAdd }: { gridId: string; canAdd: boolean }): JSX.Element {
    return (
        <Empty className="DashboardView__empty-tab" data-attr="dashboard-v2-empty-tab">
            <EmptyHeader>
                <EmptyMedia>
                    <HedgehogIdea size="8rem" />
                </EmptyMedia>
                <EmptyTitle>Every great dashboard starts with one tile</EmptyTitle>
                {!canAdd && <EmptyDescription>Tiles show up here once someone adds them.</EmptyDescription>}
            </EmptyHeader>
            {canAdd && (
                <EmptyContent>
                    <AddTileMenu gridId={gridId} label="Add tile" variant="primary" />
                </EmptyContent>
            )}
        </Empty>
    )
}

function DashboardViewContent({ header, surface, timezone, ...props }: DashboardViewProps): JSX.Element {
    const controller = useStableController(props)
    const { width, containerRef, mounted } = useContainerWidth()
    const stacked = width > 0 && width < GRID.stackBelowPx
    const [dropTarget, setDropTarget] = useState<DropTarget | null>(null)
    const sizeOf = useMemo(() => sizeOfPanels(controller.panels), [controller.panels])
    // Which sections this person opened or closed. Only the screen needs it, so the host never sees it.
    const [folds, setFolds] = useState<Record<string, boolean>>({})
    const onSectionFoldedChange = useCallback(
        (id: string, collapsed: boolean) => setFolds((previous) => ({ ...previous, [id]: collapsed })),
        []
    )
    // A new section can get the id of a removed one, and must not take over its fold.
    useEffect(() => {
        setFolds((previous) => {
            const ids = new Set(allTiles(controller.dashboard).map((tile) => tile.id))
            const kept = Object.entries(previous).filter(([id]) => ids.has(id))
            return kept.length === Object.keys(previous).length ? previous : Object.fromEntries(kept)
        })
    }, [controller.dashboard])
    const rootRef = useRef<HTMLDivElement>(null)
    const [slideshowTileId, showSlideshow] = useState<string | null>(null)
    const [editing, setEditing] = useState<{ id: string; isNew: boolean } | null>(null)
    const showEditor = useCallback(
        (id: string | null, isNew = false): void => setEditing(id === null ? null : { id, isNew }),
        []
    )
    const [lockingFilters, showLockFilters] = useState(false)
    const refresh = useDashboardRefresh(controller.refresh)
    const { capturing, downloadImage, downloadAllTabsImage, copyImage } = useDashboardImage(
        rootRef,
        controller.dashboard,
        controller.activeTabId,
        controller.onActiveTabChange
    )
    const downloadingImage = capturing !== null

    const state = useMemo<DashboardState>(() => {
        const { activeTabId, disabledReasonFor: hostReason, onEdit: hostOnEdit, ...rest } = controller
        const disabledReasonFor = (action: DashboardAction): string | null =>
            hostReason(action) ?? (stacked && action === 'placeTiles' ? STACKED_REASON : null)
        const view = (dashboard: Dashboard): Dashboard => withFolds(dashboard, folds, sizeOf)
        const dashboard = view(rest.dashboard)
        return {
            ...rest,
            dashboard,
            activeTab: activeGridTab(dashboard, activeTabId),
            isBlank: isBlankDashboard(dashboard),
            sizeOf,
            disabledReasonFor,
            isAbleTo: (action) => disabledReasonFor(action) === null,
            onEdit: (edit) => hostOnEdit(edit, view),
            onSectionFoldedChange,
            downloadImage: (format, tileId) => void downloadImage(format, tileId),
            copyImage: (tileId) => void copyImage(tileId),
            downloadAllTabsImage: (format) => void downloadAllTabsImage(format),
            downloadingImage,
            slideshowTileId,
            showSlideshow,
            showEditor,
            lockingFilters,
            showLockFilters,
            refresh: refresh.button,
            refreshTile: refresh.refreshTile,
            tileRefreshes: refresh.tileCounts,
        }
    }, [
        controller,
        stacked,
        sizeOf,
        folds,
        onSectionFoldedChange,
        downloadImage,
        downloadAllTabsImage,
        copyImage,
        downloadingImage,
        slideshowTileId,
        lockingFilters,
        refresh.button,
        refresh.refreshTile,
        refresh.tileCounts,
    ])
    const drag = useMemo<GridDragState>(() => ({ dropTarget, setDropTarget }), [dropTarget])
    const [mountScheduler] = useState(createTileMountScheduler)
    useEffect(() => () => mountScheduler.dispose(), [mountScheduler])
    const timingContext = useRef({ surface, tileCount: 0 })
    const [timing] = useState(() =>
        createDashboardTiming({
            isSettled: mountScheduler.settled,
            onReport: (report) =>
                // pinned: analytics event and property names. Renaming them breaks the dashboards that read them.
                posthog.capture('dashboard v2 loaded', {
                    surface: timingContext.current.surface,
                    tile_count: timingContext.current.tileCount,
                    trigger: report.trigger,
                    status: report.status,
                    duration_ms: report.durationMs,
                    first_result_ms: report.firstResultMs,
                    query_count: report.queryCount,
                    cached_query_count: report.cachedQueryCount,
                    failed_query_count: report.failedQueryCount,
                    slowest_query_ms: report.slowestQueryMs,
                    long_task_count: report.longTaskCount,
                    long_task_ms: report.longTaskMs,
                    page_hidden: report.pageHidden,
                    ...getJSHeapMemory(),
                }),
        })
    )
    useEffect(() => () => timing.dispose(), [timing])
    const rawFilters = controller.filters
    const boardFilters = controller.dashboard.filters
    const presets = rawFilters?.presets
    // A preset can set a field the board has no filter on, so the bar adds one for this viewer without saving it.
    const savedFilters = useMemo(
        () =>
            presets?.length && rawFilters && boardFilters
                ? [...boardFilters, ...presetFilters(presets, boardFilters, rawFilters.kinds)]
                : boardFilters,
        [presets, rawFilters, boardFilters]
    )
    const canLockFilters = state.isAbleTo('setFilterLocked')
    // A shared URL can carry any value, so one that doesn't fit its filter's type never reaches a control or panel.
    const filters = useMemo(() => {
        if (!rawFilters) {
            return undefined
        }
        // Only the board's own filters get defaults: a preset's filter stays unset until the viewer picks the preset.
        const picked = withDefaultValues(
            withLockedValues(rawFilters.values, boardFilters ?? [], canLockFilters),
            boardFilters ?? [],
            rawFilters.kinds
        )
        return { ...rawFilters, values: validFilterValues(picked, savedFilters ?? [], rawFilters.kinds) }
    }, [rawFilters, savedFilters, canLockFilters])
    const syncTooltips = props.dashboard.hoverTooltips === 'all'
    const panelHost = useMemo(
        () => ({ refresh: refresh.count, timing, timezone, syncTooltips }),
        [refresh.count, timing, timezone, syncTooltips]
    )

    const { activeTab, isAbleTo, history } = state
    const filterValues = filters?.values
    const filtersOn = !!filters && filters.kinds.length > 0 && controller.dashboard.showFilterBar !== false
    const savedDefaultTime = useMemo(() => defaultTime(boardFilters), [boardFilters])
    const applied = useMemo(
        () =>
            filtersOn && filterValues
                ? appliedFilters(
                      (savedFilters ?? []).filter((filter) => filter.type !== TIME_FILTER_TYPE),
                      filterValues
                  )
                : [],
        [filtersOn, savedFilters, filterValues]
    )
    const timeId = filtersOn ? pickableTimeFilterId(filters, savedFilters) : undefined
    const rawTime = timeId && filterValues ? filterValue(filterValues, timeId) : undefined
    // Parsing makes a new object, so the range is kept while its value is, or every chart would rerender.
    const picked = useMemo(() => parseTimeRange(rawTime), [rawTime])
    const time = picked ?? savedDefaultTime
    const filterControls = useMemo(
        () => ({
            filters: filtersOn ? filters : undefined,
            saved: filtersOn ? savedFilters : undefined,
            canChangeLocked: canLockFilters,
        }),
        [filtersOn, filters, savedFilters, canLockFilters]
    )
    const activeFilters = useMemo<ActiveFilters>(() => ({ time, filters: applied }), [time, applied])
    const tiles = useMemo(
        () => (stacked ? stackTiles(activeTab.tiles, GRID.columns, sizeOf) : activeTab.tiles),
        [stacked, activeTab.tiles, sizeOf]
    )
    timingContext.current = { surface, tileCount: everyTile(activeTab.tiles).length }

    // A layout effect runs before the tiles' own effects start their queries, so the load is open to count them.
    const loadInputs = useRef<{ refresh: number; filters: ActiveFilters; tabId: string } | null>(null)
    useLayoutEffect(() => {
        const previous = loadInputs.current
        loadInputs.current = { refresh: refresh.count, filters: activeFilters, tabId: activeTab.id }
        let trigger: DashboardLoadTrigger | null = null
        if (!previous) {
            trigger = 'load'
        } else if (previous.tabId !== activeTab.id) {
            trigger = 'tab'
        } else if (previous.refresh !== refresh.count) {
            trigger = 'refresh'
        } else if (previous.filters !== activeFilters) {
            trigger = 'filters'
        }
        if (trigger) {
            timing.begin(trigger)
        }
    }, [timing, refresh.count, activeFilters, activeTab.id])

    useUndoShortcut(history, isAbleTo)
    const boardAnnotationSettings = props.dashboard.annotations
    // A host turns annotations on by wrapping the view in a provider, such as `AnnotationsProvider`; the board adds its settings.
    const hostAnnotations = useAnnotationsContext()
    const annotationsValue = useMemo(
        () => (hostAnnotations ? { ...hostAnnotations, settings: boardAnnotationSettings ?? {} } : null),
        [hostAnnotations, boardAnnotationSettings]
    )

    return (
        <DashboardStateContext.Provider value={state}>
            <GridDragContext.Provider value={drag}>
                <FiltersContext.Provider value={activeFilters}>
                    <FilterControlsContext.Provider value={filterControls}>
                        <PanelHostContext.Provider value={panelHost}>
                            <AnnotationsContext.Provider value={annotationsValue}>
                                <TileMountContext.Provider
                                    value={capturing && !capturing.tileId ? null : mountScheduler}
                                >
                                    <CapturingTileContext.Provider value={capturing?.tileId ?? null}>
                                        <div
                                            ref={rootRef}
                                            data-quill
                                            className={clsx(
                                                'DashboardV2',
                                                downloadingImage && 'DashboardView--capturing'
                                            )}
                                        >
                                            {header}
                                            {!state.isBlank &&
                                                filters &&
                                                filters.kinds.length > 0 && (
                                                    // Stays mounted while hidden, so showing and hiding the bar can animate its height.
                                                    <div
                                                        className={clsx(
                                                            'DashboardView__filters',
                                                            !filtersOn && 'DashboardView__filters--hidden'
                                                        )}
                                                    >
                                                        <div className="DashboardView__filter-bar">
                                                            <FilterBar
                                                                filters={savedFilters ?? []}
                                                                kinds={filters.kinds}
                                                                values={filters.values}
                                                                onValueChange={filters.onValueChange}
                                                                presets={presets}
                                                                onAdd={
                                                                    isAbleTo('addFilter')
                                                                        ? (filter) =>
                                                                              state.onEdit({
                                                                                  edit: 'addFilter',
                                                                                  filter,
                                                                              })
                                                                        : undefined
                                                                }
                                                                onRemove={
                                                                    isAbleTo('removeFilter')
                                                                        ? (id) =>
                                                                              state.onEdit({ edit: 'removeFilter', id })
                                                                        : undefined
                                                                }
                                                                onUpdate={
                                                                    isAbleTo('updateFilter')
                                                                        ? (id, change) =>
                                                                              state.onEdit({
                                                                                  edit: 'updateFilter',
                                                                                  id,
                                                                                  ...change,
                                                                              })
                                                                        : undefined
                                                                }
                                                                onPlace={
                                                                    isAbleTo('setFilterPlacement')
                                                                        ? (id, placement) =>
                                                                              state.onEdit({
                                                                                  edit: 'setFilterPlacement',
                                                                                  id,
                                                                                  placement,
                                                                              })
                                                                        : undefined
                                                                }
                                                                canChangeLocked={canLockFilters}
                                                                onLockClick={
                                                                    canLockFilters
                                                                        ? () => showLockFilters(true)
                                                                        : undefined
                                                                }
                                                            />
                                                        </div>
                                                    </div>
                                                )}

                                            {!state.isBlank && <DashboardTabs locked={downloadingImage} />}
                                            <div
                                                ref={containerRef as RefObject<HTMLDivElement>}
                                                className="DashboardView__canvas"
                                            >
                                                {/* The header, filters and tabs stay outside, so a broken tab still lets a person switch tabs or undo. */}
                                                <ErrorBoundary
                                                    key={activeTab.id}
                                                    resetKey={state.dashboard}
                                                    tag="dashboards-v2-grid"
                                                    fallback={<DashboardFailed history={history} />}
                                                >
                                                    {mounted && width > 0 && (
                                                        <ChartHoverSync enabled={syncTooltips}>
                                                            <DashboardTileGrid
                                                                key={`${activeTab.id}-${stacked ? 'stacked' : 'grid'}`}
                                                                gridId={activeTab.id}
                                                                tiles={tiles}
                                                                cols={GRID.columns}
                                                                width={width}
                                                                editable={isAbleTo('placeTiles')}
                                                            />
                                                        </ChartHoverSync>
                                                    )}
                                                    {activeTab.tiles.length === 0 && (
                                                        <EmptyTab gridId={activeTab.id} canAdd={isAbleTo('addTile')} />
                                                    )}
                                                </ErrorBoundary>
                                            </div>
                                        </div>
                                        <TileSlideshow />
                                        <TileEditor
                                            editingTileId={editing?.id ?? null}
                                            isNew={editing?.isNew ?? false}
                                            dashboardRef={rootRef}
                                        />
                                        <LockFiltersDialog />
                                    </CapturingTileContext.Provider>
                                </TileMountContext.Provider>
                            </AnnotationsContext.Provider>
                        </PanelHostContext.Provider>
                    </FilterControlsContext.Provider>
                </FiltersContext.Provider>
            </GridDragContext.Provider>
        </DashboardStateContext.Provider>
    )
}
