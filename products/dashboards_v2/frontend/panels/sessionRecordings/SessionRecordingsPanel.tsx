import './SessionRecordingsPanel.css'

import { useMemo } from 'react'

import * as directorPng from '@posthog/brand/hoggies/png/director'
import { IconBug, IconCursorClick, IconKeyboard, IconLive } from '@posthog/icons'
import { Badge, Skeleton, Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import { pngHoggie } from 'lib/brand/hoggies'
import { PropertyIcon } from 'lib/components/PropertyIcon/PropertyIcon'
import { TZLabel } from 'lib/components/TZLabel'
import { dayjs } from 'lib/dayjs'
import { colonDelimitedDuration } from 'lib/utils/durations'
import { gatherIconProperties } from 'scenes/session-recordings/playlist/gatherIconProperties'
import { RecordingRowStat } from 'scenes/session-recordings/playlist/RecordingRowStat'

import { BREAKDOWN_FILTER_TYPE } from '../../filters/breakdown/breakdownFilterSpec'
import { COMPARE_FILTER_TYPE } from '../../filters/compare/compareFilterSpec'
import { TIME_FILTER_TYPE } from '../../filters/time/timeFilterSpec'
import { TimeRangePicker } from '../../filters/time/TimeRangePicker'
import type { TimeRange } from '../../filters/time/timeRangeSchema'
import { ownTime, usePanelFilters, withOwnTime } from '../../query/panelFilters'
import type { RunQuery } from '../../query/queryTypes'
import { useQueryFrames } from '../../query/useQueryFrames'
import { IgnoredFiltersNote } from '../core/IgnoredFiltersNote'
import { PanelFiltersPopover } from '../core/PanelFiltersPopover'
import { PanelMessage } from '../core/PanelView'
import { type SavedItemOption, SavedItemSelect } from '../core/SavedItemSelect'
import { SessionRecordingsLoading } from './SessionRecordingsLoading'
import {
    DEFAULT_DATE_FROM,
    DEFAULT_ORDER,
    type RecordingRow,
    type RecordingsOrder,
    type SessionRecordingsConfig,
    iconPropertiesQuery,
    recordingIcons,
    recordingRows,
    recordingsLimit,
} from './sessionRecordingsSpec'

// A recordings list has no earlier period or breakdown, so those filters would only change the cache key.
const IGNORED_FILTER_TYPES = [COMPARE_FILTER_TYPE, BREAKDOWN_FILTER_TYPE]

const HedgehogDirector = pngHoggie(directorPng)

const SAMPLE_PEOPLE = ['ada@example.com', 'grace@example.com', 'linus@example.com', 'margaret@example.com']
const SAMPLE_ICONS = { $geoip_country_code: 'US', $browser: 'Chrome', $device_type: 'Desktop', $os: 'Mac OS X' }

function sampleRows(limit: number): RecordingRow[] {
    return Array.from({ length: limit }, (_, index) => ({
        id: `sample-${index}`,
        person: SAMPLE_PEOPLE[index % SAMPLE_PEOPLE.length],
        startTime: dayjs()
            .subtract(index * 47 + 5, 'minute')
            .toISOString(),
        durationSeconds: 60 + ((index * 137) % 900),
        clickCount: (index * 7) % 40,
        keypressCount: (index * 11) % 60,
        consoleErrorCount: index % 3 === 0 ? index + 1 : 0,
        startUrl: 'https://example.com/pricing',
        ongoing: false,
    }))
}

function SortMetric({ row, order }: { row: RecordingRow; order: RecordingsOrder }): JSX.Element {
    if (order === 'console_error_count') {
        return <RecordingRowStat icon={<IconBug />} value={row.consoleErrorCount} label="Console errors" destructive />
    }
    return <>{colonDelimitedDuration(row.durationSeconds, null)}</>
}

function RecordingItem({
    row,
    order,
    icons,
    openRecording,
}: {
    row: RecordingRow
    order: RecordingsOrder
    /** Undefined while the icons load, null when they failed to. */
    icons?: Record<string, string> | null
    openRecording?: (id: string) => void
}): JSX.Element {
    return (
        <li>
            <button
                type="button"
                className="SessionRecordings__row"
                onClick={() => openRecording?.(row.id)}
                disabled={!openRecording}
                data-attr="dashboard-v2-recordings-open"
            >
                {icons && (
                    <span className="SessionRecordings__icons ph-no-capture">
                        {gatherIconProperties(icons).map(({ property, value, label }) => (
                            <Tooltip key={property}>
                                <TooltipTrigger render={<span className="SessionRecordings__icon" />}>
                                    <PropertyIcon property={property} value={value} />
                                </TooltipTrigger>
                                <TooltipContent className="ph-no-capture">{label}</TooltipContent>
                            </Tooltip>
                        ))}
                    </span>
                )}
                {icons === undefined && (
                    <span className="SessionRecordings__icons">
                        {Array.from({ length: 4 }, (_, icon) => (
                            <Skeleton key={icon} className="SessionRecordings__skeletonIcon" />
                        ))}
                    </span>
                )}
                <span className="SessionRecordings__text">
                    <span className="SessionRecordings__title">
                        <span className="SessionRecordings__person ph-no-capture" title={row.person}>
                            {row.person}
                        </span>
                        {row.ongoing && (
                            <Tooltip>
                                <TooltipTrigger render={<span className="SessionRecordings__live" />}>
                                    <IconLive />
                                </TooltipTrigger>
                                <TooltipContent>This recording is still ongoing.</TooltipContent>
                            </Tooltip>
                        )}
                    </span>
                    <span className="SessionRecordings__stats">
                        <RecordingRowStat icon={<IconCursorClick />} value={row.clickCount} label="Clicks" />
                        <RecordingRowStat icon={<IconKeyboard />} value={row.keypressCount} label="Key presses" />
                        {row.consoleErrorCount > 0 && order !== 'console_error_count' && (
                            <RecordingRowStat
                                icon={<IconBug />}
                                value={row.consoleErrorCount}
                                label="Console errors"
                                destructive
                            />
                        )}
                        <TZLabel time={row.startTime} />
                        <span className="SessionRecordings__metric">
                            <SortMetric row={row} order={order} />
                        </span>
                    </span>
                    {row.startUrl && (
                        <span className="SessionRecordings__url ph-no-capture" title={`First URL: ${row.startUrl}`}>
                            {row.startUrl}
                        </span>
                    )}
                </span>
            </button>
        </li>
    )
}

function RecordingList({
    rows,
    order,
    icons,
    openRecording,
}: {
    rows: RecordingRow[]
    order: RecordingsOrder
    icons: (id: string) => Record<string, string> | null | undefined
    openRecording?: (id: string) => void
}): JSX.Element {
    return (
        <ul className="SessionRecordings">
            {rows.map((row) => (
                <RecordingItem
                    key={row.id}
                    row={row}
                    order={order}
                    icons={icons(row.id)}
                    openRecording={openRecording}
                />
            ))}
        </ul>
    )
}

/** The collections and saved filters a tile can be narrowed to. The host loads them, so the panel fetches nothing. */
export type UseRecordingScopeOptions = () => {
    collectionOptions: SavedItemOption[]
    savedFilterOptions: SavedItemOption[]
    loading?: boolean
}

const NO_SCOPE_OPTIONS: ReturnType<UseRecordingScopeOptions> = { collectionOptions: [], savedFilterOptions: [] }
const useNoScopeOptions: UseRecordingScopeOptions = () => NO_SCOPE_OPTIONS

/** The collection, saved filter and date range the list runs on, as v1's replay widget offers them. */
function ScopeBar({
    config,
    setConfig,
    useScopeOptions,
}: {
    config: SessionRecordingsConfig
    setConfig?: (config: SessionRecordingsConfig) => void
    useScopeOptions: UseRecordingScopeOptions
}): JSX.Element {
    const { collectionOptions, savedFilterOptions, loading } = useScopeOptions()
    const scope = config.query.scope ?? {}
    const withTime = (time: TimeRange | undefined): SessionRecordingsConfig => ({
        ...config,
        filterOverrides: withOwnTime(config.filterOverrides, time),
    })
    const setScope = (next: typeof scope, base: SessionRecordingsConfig = config): void => {
        const cleaned = Object.fromEntries(Object.entries(next).filter(([, value]) => value !== undefined))
        const { scope: _, ...query } = base.query
        setConfig?.({ ...base, query: Object.keys(cleaned).length > 0 ? { ...query, scope: cleaned } : query })
    }
    const ownRange = !scope.saved_filter && !scope.collection ? ownTime(config.filterOverrides) : undefined
    const applied = [scope.collection, scope.saved_filter, ownRange].filter(Boolean).length
    const clear = (): void => {
        const { date_from, ...query } = config.query
        setScope({}, { ...withTime(undefined), query: { ...query, date_from: date_from ?? DEFAULT_DATE_FROM } })
    }
    return (
        <PanelFiltersPopover applied={applied} onClear={setConfig && clear}>
            <SavedItemSelect
                label="Collection"
                noneLabel="No collection"
                unavailableLabel="Unavailable collection"
                value={scope.collection}
                options={collectionOptions}
                loading={loading}
                onChange={setConfig && ((collection) => setScope({ ...scope, collection }))}
                dataAttr="dashboard-v2-recordings-collection"
            />
            <SavedItemSelect
                label="Saved filter"
                noneLabel="No saved filter"
                unavailableLabel="Unavailable saved filter"
                value={scope.saved_filter}
                options={savedFilterOptions}
                loading={loading}
                onChange={
                    setConfig &&
                    ((saved_filter) => {
                        // A saved filter brings its own date range, as in v1, so the tile's own steps aside.
                        const { date_from, ...query } = config.query
                        const base = saved_filter
                            ? { ...withTime(undefined), query }
                            : { ...config, query: { ...query, date_from: date_from ?? DEFAULT_DATE_FROM } }
                        setScope({ ...scope, saved_filter }, base)
                    })
                }
                dataAttr="dashboard-v2-recordings-saved-filter"
            />
            {!scope.saved_filter && !scope.collection && (
                <TimeRangePicker
                    value={ownTime(config.filterOverrides)}
                    emptyLabel="Board's date range"
                    disabled={!setConfig}
                    onClear={() => setConfig?.(withTime(undefined))}
                    onChange={(time) => setConfig?.(withTime(time))}
                />
            )}
        </PanelFiltersPopover>
    )
}

function LoadedRecordings({
    config,
    runQuery,
    openRecording,
}: {
    config: SessionRecordingsConfig
    runQuery: RunQuery
    openRecording?: (id: string) => void
}): JSX.Element {
    const order = config.query.order ?? DEFAULT_ORDER
    // A saved filter runs on its own date range, so neither the board's range nor the tile's reaches it.
    const ignored = config.query.scope?.saved_filter
        ? [...IGNORED_FILTER_TYPES, TIME_FILTER_TYPE]
        : IGNORED_FILTER_TYPES
    const { time, filters, rejectedOverrides } = usePanelFilters(config, ignored)
    const [state] = useQueryFrames(
        [
            {
                query: { language: 'query', query: { ...config.query, limit: recordingsLimit(config.query.limit) } },
                ...(time ? { time } : {}),
                ...(filters.length > 0 ? { filters } : {}),
            },
        ],
        runQuery
    )
    const rows = useMemo(() => (state.status === 'ready' ? recordingRows(state.frames) : []), [state])
    const iconRequests = useMemo(
        () => (rows.length > 0 ? [{ query: { language: 'hogql' as const, query: iconPropertiesQuery(rows) } }] : []),
        [rows]
    )
    const [iconState] = useQueryFrames(iconRequests, runQuery)
    const icons = useMemo(() => {
        if (iconState?.status === 'ready') {
            return recordingIcons(iconState.frames)
        }
        return iconState?.status === 'error' ? null : undefined
    }, [iconState])
    if (state.status === 'loading') {
        return <SessionRecordingsLoading rows={recordingsLimit(config.query.limit)} />
    }
    if (state.status === 'error') {
        return <PanelMessage problem="failedQuery" title="Recordings didn't load" description={state.message} />
    }
    const ignoredNote = <IgnoredFiltersNote count={rejectedOverrides} noun="tile" />
    if (rows.length === 0) {
        return (
            <>
                {ignoredNote}
                <PanelMessage
                    problem="empty"
                    illustration={<HedgehogDirector className="SessionRecordings__hoggie" />}
                    title="No matching recordings"
                    description={
                        config.query.scope
                            ? "No recordings match. If this tile uses a collection or saved filter, check it's still available to you."
                            : 'No recordings match this time range and these filters. Try a wider date range or fewer filters.'
                    }
                />
            </>
        )
    }
    return (
        <div
            className={
                state.refreshing
                    ? 'SessionRecordings__frame SessionRecordings__frame--refreshing'
                    : 'SessionRecordings__frame'
            }
            aria-busy={state.refreshing}
        >
            {ignoredNote}
            <RecordingList
                rows={rows}
                order={order}
                icons={(id) => (icons ? (icons.get(id) ?? {}) : icons)}
                openRecording={openRecording}
            />
        </div>
    )
}

export function SessionRecordingsPanel({
    config,
    runQuery,
    openRecording,
    setConfig,
    useScopeOptions = useNoScopeOptions,
}: {
    config: SessionRecordingsConfig
    setConfig?: (config: SessionRecordingsConfig) => void
    /** A hook the host supplies. Left out, the tile offers no collections or saved filters. */
    useScopeOptions?: UseRecordingScopeOptions
    /** Left out, the panel draws made-up recordings and runs nothing. */
    runQuery?: RunQuery
    openRecording?: (id: string) => void
}): JSX.Element {
    if (runQuery) {
        return (
            <div className="SessionRecordings__panel">
                <ScopeBar config={config} setConfig={setConfig} useScopeOptions={useScopeOptions} />
                <LoadedRecordings config={config} runQuery={runQuery} openRecording={openRecording} />
            </div>
        )
    }
    return (
        <div className="SessionRecordings__sample" data-attr="dashboard-v2-sample-data">
            <Tooltip>
                <TooltipTrigger render={<Badge className="SessionRecordings__sampleBadge" tabIndex={0} />}>
                    Sample data
                </TooltipTrigger>
                <TooltipContent className="SessionRecordings__sampleTooltip">
                    These recordings are made up. Yours show here once they start coming in.
                </TooltipContent>
            </Tooltip>
            <div className="SessionRecordings__faded" aria-hidden="true">
                <RecordingList
                    rows={sampleRows(recordingsLimit(config.query.limit))}
                    order={config.query.order ?? DEFAULT_ORDER}
                    icons={() => SAMPLE_ICONS}
                />
            </div>
        </div>
    )
}
