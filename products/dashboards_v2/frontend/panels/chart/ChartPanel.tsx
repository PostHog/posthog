import './ChartPanel.css'

import clsx from 'clsx'
import { Suspense, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react'

import { AnnotationMarkers } from '../../annotations/AnnotationMarkers'
import { AnnotationsContext, useAnnotationsContext } from '../../annotations/annotationsContext'
import { mergeAnnotationSettings } from '../../annotations/annotationSettings'
import { COMPARE_FILTER_TYPE } from '../../filters/compare/compareFilterSpec'
import { FilterControlsContext, FiltersContext } from '../../filters/filtersContext'
import { TIME_FILTER_TYPE } from '../../filters/time/timeFilterSpec'
import type { DataFrame, RunQuery } from '../../query/queryTypes'
import { useQueryFrames } from '../../query/useQueryFrames'
import { ErrorBoundary, PANEL_ERROR_TAG } from '../core/ErrorBoundary'
import { type ContentPanel } from '../core/panelSchema'
import { HoldsLoad, PanelCrashed, PanelLoading, PanelMessage } from '../core/PanelView'
import { useTileBackground } from '../core/tileBackground'
import { type TileWarning, useTileWarning } from '../core/tileWarning'
import {
    CLICK_NONE,
    type ChartClick,
    type ChartClickAction,
    chartClickTitle,
    resolveChartClick,
    withClickProperty,
} from './chartClick'
import { ChartClickMenu, type OpenChartClick } from './ChartClickMenu'
import {
    type ChartConfig,
    chartFilters,
    chartTargets,
    chartTimeOverride,
    hasNoOwnRange,
    rejectedOverrideCount,
} from './chartSpec'
import { type TargetFailure, combineTargetResults } from './data/targetResults'
import { showFrames } from './shownFrames'
import type { ChartStates, VizDefinition } from './vizTypes'

function DefaultEmpty(): JSX.Element {
    return (
        <PanelMessage
            problem="empty"
            title="There are no results for this query"
            description="Try changing the date range or the filters."
        />
    )
}

function DefaultError({ message }: { message: string }): JSX.Element {
    return <PanelMessage problem="failedQuery" title="Couldn't run this query" description={message} />
}

// The tile's warning icon carries the whole message, which the error state cuts short.
function QueryFailed({ message, children }: { message: string; children: JSX.Element }): JSX.Element {
    const warning = useMemo(
        () => ({ title: "Couldn't run this query", items: [{ label: 'Error', detail: message }] }),
        [message]
    )
    useTileWarning(warning)
    return children
}

function failureWarning(failures: TargetFailure[]): TileWarning | null {
    if (failures.length === 0) {
        return null
    }
    return {
        title: failures.length === 1 ? "1 query couldn't run" : `${failures.length} queries couldn't run`,
        items: failures.map(({ refId, message }) => ({ label: `Query ${refId}`, detail: message })),
    }
}

function TargetFailures({ failures }: { failures: TargetFailure[] }): JSX.Element | null {
    const warning = useMemo(() => failureWarning(failures), [failures])
    const shownByTile = useTileWarning(warning)
    if (!warning || shownByTile) {
        return null
    }
    const lines = warning.items.map(({ label, detail }) => `${label} couldn't run. ${detail}`)
    // Clamped to keep the chart in view, so hovering shows every message in full.
    return (
        <p className="ChartPanel__note ChartPanel__failures" title={lines.join('\n')}>
            {lines.join(' ')}
        </p>
    )
}

function IgnoredOverrides({ count }: { count: number }): JSX.Element | null {
    if (count === 0) {
        return null
    }
    return (
        <p
            className="ChartPanel__note ChartPanel__ignored"
            title="This dashboard has no filter of that kind, or the saved value doesn't fit it."
        >
            {count === 1
                ? "1 of this chart's filters isn't applied"
                : `${count} of this chart's filters aren't applied`}
        </p>
    )
}

/** Returns one of `ACCENT_COLORS`, any CSS color, or null for the tile's own background. */
export type ChartBackgroundColor = (chart: { panel: ContentPanel<ChartConfig>; frames: DataFrame[] }) => string | null

export function hasNoValues(frames: DataFrame[]): boolean {
    return frames.every((frame) => frame.fields.every((field) => field.values.length === 0))
}

/** Whether a result has nothing to draw over time, such as a total, which has no time field. */
export function hasNoTimes(frames: DataFrame[]): boolean {
    return frames.every((frame) => !frame.fields.some((field) => field.type === 'time' && field.values.length > 0))
}

function ChartData({
    panel,
    viz,
    runQuery,
    states,
    backgroundColor,
    clickActions,
    defaultClick,
}: {
    panel: ContentPanel<ChartConfig>
    viz: VizDefinition
    runQuery: RunQuery
    states?: ChartStates
    backgroundColor?: ChartBackgroundColor
    clickActions?: ChartClickAction[]
    defaultClick?: string
}): JSX.Element {
    const { time: surroundingTime, filters: surroundingFilters } = useContext(FiltersContext)
    const annotations = useAnnotationsContext()
    const ownAnnotations = panel.config.annotations
    const readsOtherProject = [
        panel.config.project,
        ...(panel.config.targets ?? []).map((target) => target.project),
    ].some((project) => project !== undefined && project !== annotations?.projectId)
    const chartAnnotations = useMemo(
        () =>
            annotations && viz.drawsAnnotations && !readsOtherProject
                ? {
                      ...annotations,
                      settings: mergeAnnotationSettings(annotations.settings, ownAnnotations),
                  }
                : null,
        [annotations, ownAnnotations, viz.drawsAnnotations, readsOtherProject]
    )
    const filterKinds = useContext(FilterControlsContext).filters?.kinds
    const ignoredTypes = useMemo(
        () => [
            ...(panel.config.ignoredFilterTypes ?? []),
            ...(viz.ignoredFilterTypes ?? []),
            // A chart that can't draw an earlier period runs its query without one.
            ...(viz.drawsPrevious ? [] : [COMPARE_FILTER_TYPE]),
        ],
        [panel.config.ignoredFilterTypes, viz.ignoredFilterTypes, viz.drawsPrevious]
    )
    const filters = useMemo(
        () => chartFilters(surroundingFilters, panel.config.filterOverrides, ignoredTypes, filterKinds),
        [surroundingFilters, panel.config.filterOverrides, ignoredTypes, filterKinds]
    )
    const ignoredOverrides = useMemo(
        () => rejectedOverrideCount(panel.config.filterOverrides, filterKinds),
        [panel.config.filterOverrides, filterKinds]
    )
    const ignoresTime = ignoredTypes.includes(TIME_FILTER_TYPE)
    const time = chartTimeOverride(panel.config) ?? (ignoresTime ? undefined : surroundingTime)
    const targets = chartTargets(panel.config)
    // Filters are left out when empty, so a chart's cached result from before any filter existed still matches.
    const results = useQueryFrames(
        targets.map(({ query, legend, project = panel.config.project }) => ({
            query,
            time,
            ...(project ? { project } : {}),
            ...(legend ? { legend } : {}),
            ...(filters.length > 0 ? { filters } : {}),
        })),
        runQuery
    )
    // Rebuilt only when a result arrives, so the chart keeps its frames, and skips a redraw, on every other render.
    const result = useMemo(
        () => combineTargetResults(chartTargets(panel.config), results, !!panel.config.targets),
        [results, panel.config]
    )
    const chart = useRef({}).current
    useEffect(() => {
        if (result.status !== 'ready') {
            return
        }
        return showFrames(panel, chart, result.frames)
    }, [panel, result, chart])
    const frames = result.status === 'ready' ? result.frames : null
    useTileBackground(
        useMemo(() => (frames && backgroundColor?.({ panel, frames })) || null, [backgroundColor, panel, frames])
    )
    // The kind of chart wins over the host's defaults, which win over the built-in states.
    const Loading = viz.Loading ?? states?.Loading ?? PanelLoading
    const Empty = viz.Empty ?? states?.Empty ?? DefaultEmpty
    const ErrorState = viz.Error ?? states?.Error ?? DefaultError
    const isEmpty = viz.isEmpty ?? states?.isEmpty ?? hasNoValues
    const controls = useContext(FilterControlsContext)
    // A chart with its own range, or one that ignores time, ignores the surrounding one, so a drag across it must not change that range.
    const vizControls = useMemo(
        () =>
            chartTimeOverride(panel.config) || ignoresTime
                ? { ...controls, saved: controls.saved?.filter((filter) => filter.type !== TIME_FILTER_TYPE) }
                : controls,
        [controls, panel.config, ignoresTime]
    )
    // Charts draw on a canvas and only report what was clicked, so the menu opens where the pointer last went down.
    const pointer = useRef({ x: 0, y: 0, modified: false })
    const handledClick = useRef(false)
    const click = panel.config.click ?? defaultClick ?? CLICK_NONE
    const itemsClickable = !!viz.clickable && click !== CLICK_NONE && !!clickActions?.length
    const [openClick, setOpenClick] = useState<OpenChartClick | null>(null)
    const onItemClick = useCallback(
        (event: ChartClick) => {
            const { x, y, modified } = pointer.current
            const clicked = withClickProperty(event, panel.config.clickProperty)
            const resolved = resolveChartClick(click, clickActions ?? [], clicked, { panel, controls }, modified)
            handledClick.current = !!resolved
            if (resolved && 'run' in resolved) {
                resolved.run.onSelect?.()
            } else if (resolved) {
                setOpenClick({ title: chartClickTitle(clicked), actions: resolved.menu, x, y })
            }
        },
        [click, clickActions, panel, controls]
    )

    // The panel's config check already parsed them, and a transforming schema must not run twice.
    const options = panel.config.viz.options ?? {}
    if (result.status === 'loading') {
        return <Loading options={options} />
    }
    if (result.status === 'error') {
        return (
            <QueryFailed message={result.message}>
                <ErrorState message={result.message} options={options} />
            </QueryFailed>
        )
    }
    return (
        <div
            className={clsx('ChartPanel__frame', result.refreshing && 'ChartPanel__frame--refreshing')}
            // Always rendered, so the chart inside keeps its instance when a refresh starts or ends.
            aria-busy={result.refreshing || undefined}
            // A right-click on an item opens every action in place of the tile's menu. Charts only report clicks, so
            // the right-click is replayed as a click at the same point to find the item under it.
            onContextMenuCapture={(event) => {
                if (!itemsClickable || !(event.target instanceof Element)) {
                    return
                }
                pointer.current = { x: event.clientX, y: event.clientY, modified: true }
                handledClick.current = false
                event.target.dispatchEvent(
                    new MouseEvent('click', { bubbles: true, clientX: event.clientX, clientY: event.clientY })
                )
                if (handledClick.current) {
                    event.preventDefault()
                    event.stopPropagation()
                }
            }}
            onPointerDownCapture={(event) => {
                pointer.current = {
                    x: event.clientX,
                    y: event.clientY,
                    modified: event.shiftKey || event.metaKey || event.ctrlKey,
                }
            }}
        >
            <TargetFailures failures={result.failures} />
            <IgnoredOverrides count={ignoredOverrides} />
            {isEmpty(result.frames, options) ? (
                <Empty options={options} />
            ) : (
                <FilterControlsContext.Provider value={vizControls}>
                    <ErrorBoundary resetKey={result.frames} tag={PANEL_ERROR_TAG} fallback={<PanelCrashed />}>
                        <Suspense
                            fallback={
                                <>
                                    <HoldsLoad />
                                    <Loading options={options} />
                                </>
                            }
                        >
                            <AnnotationsContext.Provider value={chartAnnotations}>
                                <viz.Component
                                    frames={result.frames}
                                    options={options}
                                    onItemClick={itemsClickable ? onItemClick : undefined}
                                    overlay={
                                        viz.drawsAnnotations ? (
                                            <AnnotationMarkers interval={result.frames[0]?.meta?.interval} />
                                        ) : undefined
                                    }
                                />
                            </AnnotationsContext.Provider>
                        </Suspense>
                    </ErrorBoundary>
                </FilterControlsContext.Provider>
            )}
            <ChartClickMenu open={openClick} onClose={() => setOpenClick(null)} />
        </div>
    )
}

export function ChartPanel({
    panel,
    vizTypes,
    runQuery,
    states,
    backgroundColor,
    clickActions,
    defaultClick,
}: {
    panel: ContentPanel<ChartConfig>
    vizTypes: VizDefinition[]
    runQuery?: RunQuery
    states?: ChartStates
    backgroundColor?: ChartBackgroundColor
    clickActions?: ChartClickAction[]
    defaultClick?: string
}): JSX.Element {
    const { time: surroundingTime } = useContext(FiltersContext)
    const viz = vizTypes.find((candidate) => candidate.type === panel.config.viz.type)
    if (!viz) {
        return (
            <PanelMessage
                problem="unknownType"
                title="This chart type isn't available"
                description="This dashboard can't draw charts of this type."
            />
        )
    }
    // A host that passes no runner has no data to show, so the tile names its kind of chart instead.
    if (!runQuery) {
        return <PanelMessage title={viz.label} />
    }
    if (!(chartTimeOverride(panel.config) ?? surroundingTime) && chartTargets(panel.config).some(hasNoOwnRange)) {
        return (
            <PanelMessage
                problem="invalidSettings"
                title="This chart needs a time range"
                description="PromQL and LogQL queries don't carry one, so set one on the chart or the dashboard."
            />
        )
    }
    return (
        <ChartData
            panel={panel}
            viz={viz}
            runQuery={runQuery}
            states={states}
            backgroundColor={backgroundColor}
            clickActions={clickActions}
            defaultClick={defaultClick}
        />
    )
}
