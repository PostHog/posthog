import { focusManager } from '@tanstack/react-query'
import { useFocusEffect, useIsFocused } from 'expo-router'
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react'

import type { BudgetFamily } from '@/api/budget'
import { serverNow } from '@/api/serverClock'
import { addSessionEndTask } from '@/auth/authStore'
import { sleep } from '@/lib/sleep'
import { useNow } from '@/lib/useNow'
import type { Freshness } from '@/model/views'

import { type RefreshTrigger, trackViewsRefreshed, type ViewsScreen } from './analytics'
import {
    type BlockedState,
    blockedState,
    cacheTargetPassed,
    dashboardFloorUntil,
    HINT_MS,
    hasGoodValue,
    isDue,
    isEligible,
    RECHECK_MS,
    REFRESH_MIN_MS,
    readFloorPassed,
    refreshHintText,
    type StatusLine,
    statusLine,
} from './freshness'
import { type JobResult, type ReadResult, type RefreshMode, viewsQueue } from './refreshQueue'
import { useItemErrors } from './viewsCache'

addSessionEndTask(() => {
    viewsQueue.reset()
})

/** One data item on a screen: a Number or Chart pin, a dashboard tile, the insight, or the web analytics overview. */
export interface RefreshItem {
    /** The freshness key. Items with one key share one cache entry and one request. */
    key: string
    family: BudgetFamily
    /** Reads the cached snapshot when called, so a pass sees what an earlier step of the same pass wrote. */
    snapshot: () => Freshness | undefined
    /** Sends one read and writes the result to the cache, also on failure (`readAt`, `refreshFailed`). */
    read: (mode: RefreshMode, signal: AbortSignal) => Promise<ReadResult>
    /**
     * A pull's read for an item still inside its window: `force_cache` for insights, `blocking` for `POST query/`,
     * which has no cache-only read and returns its cache inside the window.
     */
    windowMode: 'force_cache' | 'blocking'
    /**
     * False for an insight whose kind the phone cannot draw. It shows the web card whatever its result, so no pass
     * computes it. Before the first read the kind is unknown, so it is drawable. Missing means drawable.
     */
    drawable?: () => boolean
    /** Pinned dashboard cache reads seed snapshots before a tile's first compute, so those items can be due at once. */
    openDue?: () => boolean
}

/** The dashboard read that carries every tile. A dashboard read counts as a read of each tile it carries. */
export interface RefreshContainer {
    /** Changes with the range override, which starts a new open path. */
    key: string
    family: BudgetFamily
    readAt: () => number | null
    /** `GET dashboards/{id}/?refresh=force_cache`. */
    read: (signal: AbortSignal) => Promise<ReadResult>
    /** `Dashboard.last_refresh`, for the web's shared bulk floor. */
    lastRefresh: () => string | null
}

/** A list read that pull and focus also refresh: the pin list and the web-viewed dashboards in Recent. */
export interface RefreshList {
    key: string
    /** Device ms of the last successful read, 0 when never read. */
    updatedAt: () => number
    refetch: () => Promise<unknown>
}

export interface ViewRefreshOptions {
    screen: ViewsScreen
    dataScope: string
    screenKey: string
    /** Every data item, in screen order (top first). */
    items: readonly RefreshItem[]
    /** The keys on screen now. Undefined until the list reports them: the first `INITIAL_VISIBLE_ROWS` items count. */
    visibleKeys?: ReadonlySet<string>
    container?: RefreshContainer | null
    lists?: readonly RefreshList[]
    /** False while signed out, loading, or without the Views scopes: no pass runs. */
    enabled: boolean
    /** Changes when the user picks another range, so the next first read reports `range`. */
    rangeKey?: string
}

export interface ViewRefresh {
    status: StatusLine
    /** A read of the screen runs, or a pull's feedback still shows. */
    busy: boolean
    hint: string | null
    blocked: BlockedState
    pulling: boolean
    onPull: () => void
    refreshItem: (key: string) => boolean
    /**
     * "Try again" on a screen with nothing to show: the dashboard read, or `blocking` for each item without a value. It
     * goes out even inside the minute floor, and it never forces.
     */
    retry: () => void
}

type PassTrigger = RefreshTrigger | 'open'

interface PassCounters {
    jobs: Promise<JobResult>[]
}

/** A list renders this many rows first (`initialNumToRender`). */
export const INITIAL_VISIBLE_ROWS = 6

function useQueueBusy(group: string): boolean {
    const subscribe = useCallback((listener: () => void) => viewsQueue.subscribe(listener), [])
    return useSyncExternalStore(subscribe, () => viewsQueue.isBusy(group))
}

// A list reports what it shows only after its rows lay out, which is after the first paint. Until then the rows it
// renders first count as visible, so a long dashboard does not compute every stale tile on open.
function visibleOf(options: ViewRefreshOptions): RefreshItem[] {
    const { items, visibleKeys } = options
    return visibleKeys ? items.filter((item) => visibleKeys.has(item.key)) : items.slice(0, INITIAL_VISIBLE_ROWS)
}

function visibleStatus(options: ViewRefreshOptions, busy: boolean): StatusLine {
    return statusLine(
        visibleOf(options).map((item) => item.snapshot()),
        busy
    )
}

function drawable(item: RefreshItem): boolean {
    return item.drawable?.() !== false
}

/** The queue group: one per screen and range, so the reads of a range the user left can be dropped. */
function groupOf(options: Pick<ViewRefreshOptions, 'dataScope' | 'screenKey' | 'rangeKey'>): string {
    const screen = `${options.dataScope}|${options.screenKey}`
    return options.rangeKey === undefined ? screen : `${screen}|${options.rangeKey}`
}

function maxAgeSeconds(snapshots: readonly (Freshness | undefined)[], now: number): number | null {
    const times = snapshots.flatMap((snapshot) => (snapshot?.lastRefreshAt ? [Date.parse(snapshot.lastRefreshAt)] : []))
    return times.length > 0 ? Math.round((now - Math.min(...times)) / 1000) : null
}

function blockedFor(options: ViewRefreshOptions, now: number = serverNow()): BlockedState {
    const snapshots = visibleOf(options).map((item) => item.snapshot())
    return blockedState({
        snapshots,
        dashboardFloorUntil: options.container
            ? dashboardFloorUntil(options.container.lastRefresh(), snapshots, now)
            : null,
        now,
    })
}

function canRefreshDashboard(options: ViewRefreshOptions, read: JobResult | null, now: number): boolean {
    const { container } = options
    if (!container) {
        return false
    }
    // A pinned preview can already have read this dashboard within the automatic minute floor.
    const hasRecentRead = read
        ? read.status === 'ok'
        : !readFloorPassed(container.readAt()) && !useItemErrors.getState().errors[container.key]
    return hasRecentRead && !blockedFor(options, now).blocked
}

function dashboardReadMode(snapshot: Freshness | undefined, canRefresh: boolean, now: number): RefreshMode | null {
    if (!hasGoodValue(snapshot) || cacheTargetPassed(snapshot, now)) {
        return 'blocking'
    }
    return canRefresh && isEligible(snapshot, now) ? 'force_blocking' : null
}

export function useViewRefresh(options: ViewRefreshOptions): ViewRefresh {
    const optionsRef = useRef(options)
    optionsRef.current = options
    const { enabled } = options
    const group = groupOf(options)
    const isFocused = useIsFocused()
    const isFocusedRef = useRef(isFocused)
    isFocusedRef.current = isFocused
    const passGeneration = useRef(0)
    const lastGroup = useRef(group)
    const lastEnabled = useRef(enabled)
    if (lastGroup.current !== group || lastEnabled.current !== enabled) {
        lastGroup.current = group
        lastEnabled.current = enabled
        passGeneration.current += 1
    }

    const stillActive = useCallback((generation: number, passGroup: string): boolean => {
        return (
            passGeneration.current === generation &&
            isFocusedRef.current &&
            optionsRef.current.enabled &&
            groupOf(optionsRef.current) === passGroup
        )
    }, [])

    const queueBusy = useQueueBusy(group)
    const [pulling, setPulling] = useState(false)
    const [hint, setHint] = useState<{ text: string; generation: number } | null>(null)
    useEffect(() => {
        if (!hint) {
            return
        }
        const timer = setTimeout(() => setHint(null), HINT_MS)
        return () => clearTimeout(timer)
    }, [hint])
    const refreshInFlight = useRef(false)
    const busy = queueBusy || pulling
    const pendingRangeTrigger = useRef(false)
    const lastRangeKey = useRef(options.rangeKey)
    if (lastRangeKey.current !== options.rangeKey) {
        lastRangeKey.current = options.rangeKey
        pendingRangeTrigger.current = true
    }
    useNow(30_000)

    const containerReading = useRef<Promise<JobResult> | null>(null)
    const dashboardOpenGroup = useRef<string | null>(group)
    const itemReads = useRef(new Map<string, Promise<JobResult>>())
    const recoverOnEnable = useRef(false)

    const recordEmptyFailure = useCallback((key: string, result: JobResult, hasValue: () => boolean): void => {
        if ((result.status === 'failed' || result.status === 'capped') && !hasValue()) {
            const errors = useItemErrors.getState()
            if (!errors.errors[key]) {
                errors.set(key, 'failed')
            }
        }
    }, [])

    const send = useCallback(
        (
            counters: PassCounters,
            key: string,
            family: BudgetFamily,
            mode: RefreshMode,
            read: RefreshItem['read'],
            userRetry = false
        ) => {
            const job = viewsQueue.enqueue({
                key,
                family,
                group: groupOf(optionsRef.current),
                mode,
                run: read,
                userRetry,
            })
            itemReads.current.set(key, job)
            counters.jobs.push(job)
            void job.then((result) =>
                recordEmptyFailure(key, result, () => {
                    const item = optionsRef.current.items.find((candidate) => candidate.key === key)
                    return !item || hasGoodValue(item.snapshot())
                })
            )
        },
        [recordEmptyFailure]
    )

    const readContainer = useCallback(
        (counters: PassCounters, container: RefreshContainer, userRetry = false): Promise<JobResult> => {
            const job = viewsQueue.enqueue({
                key: container.key,
                family: container.family,
                group: groupOf(optionsRef.current),
                mode: 'force_cache',
                run: (_mode, signal) => container.read(signal),
                userRetry,
            })
            counters.jobs.push(job)
            void job.then((result) => recordEmptyFailure(container.key, result, () => container.readAt() !== null))
            containerReading.current = job
            return job
        },
        [recordEmptyFailure]
    )

    const report = useCallback(
        (
            screen: ViewsScreen,
            trigger: PassTrigger,
            results: JobResult[],
            startedAt: number,
            ageAtStart: number | null,
            blocked: BlockedState | null,
            hintShown = false
        ): void => {
            const sent = results.filter((result) => ['ok', 'failed'].includes(result.status))
            const capped = results.find((result) => result.status === 'capped')
            const reported: RefreshTrigger | null = trigger === 'open' ? null : trigger
            if (!reported) {
                return
            }
            const quiet = (reported === 'focus' || reported === 'foreground') && sent.length === 0 && !capped
            if (quiet) {
                return
            }
            trackViewsRefreshed({
                trigger: reported,
                screen,
                hintShown,
                itemsRequested: sent.length,
                itemsForced: sent.filter((result) => result.forced).length,
                itemsComputed: sent.filter((result) => result.computed).length,
                itemsFailed: sent.filter((result) => result.status === 'failed').length,
                durationMs: Date.now() - startedAt,
                maxAgeSeconds: ageAtStart,
                blockedUntil:
                    blocked?.blocked && blocked.until !== null
                        ? Math.max(0, Math.round((blocked.until - serverNow()) / 1000))
                        : null,
                blockedReason: blocked?.blocked ? blocked.reason : null,
                cappedFamily: capped?.family ?? null,
            })
        },
        []
    )

    const refetchLists = useCallback(async (minAgeMs: number): Promise<void> => {
        await Promise.allSettled(
            (optionsRef.current.lists ?? [])
                .filter((list) => Date.now() - list.updatedAt() >= minAgeMs)
                .map(async (list) => list.refetch())
        )
    }, [])

    /** Open path for items seen for the first time: on mount, when they scroll into view, or after a range change. */
    const openItems = useCallback(
        async (
            fresh: RefreshItem[],
            trigger: PassTrigger,
            counters: PassCounters,
            generation: number,
            passGroup: string,
            recovering: boolean
        ) => {
            const current = optionsRef.current
            const startedAt = Date.now()
            const age = maxAgeSeconds(
                fresh.map((item) => item.snapshot()),
                serverNow()
            )
            const pendingContainer = current.container && containerReading.current
            const containerRead = pendingContainer ? await pendingContainer : null
            if (!stillActive(generation, passGroup)) {
                return
            }
            let canRefresh = false
            const now = serverNow()
            if (current.container && dashboardOpenGroup.current === passGroup && fresh.length > 0) {
                dashboardOpenGroup.current = null
                canRefresh = canRefreshDashboard(optionsRef.current, containerRead, now)
            }
            for (const item of fresh) {
                const previous = recovering ? await itemReads.current.get(item.key) : undefined
                if (!stillActive(generation, passGroup)) {
                    return
                }
                if (!optionsRef.current.items.some((candidate) => candidate.key === item.key)) {
                    continue
                }
                const failed = previous?.status === 'failed'
                const snapshot = item.snapshot()
                if (!drawable(item)) {
                    continue
                }
                if (failed) {
                    send(counters, item.key, item.family, 'blocking', item.read, true)
                } else if (current.container) {
                    const mode = dashboardReadMode(snapshot, canRefresh, now)
                    if (mode) {
                        send(counters, item.key, item.family, mode, item.read)
                    }
                } else if (item.openDue?.() ?? isDue(snapshot)) {
                    send(counters, item.key, item.family, 'blocking', item.read)
                }
            }
            report(current.screen, trigger, await Promise.all(counters.jobs), startedAt, age, null)
        },
        [report, send, stillActive]
    )

    const focusPass = useCallback(
        async (trigger: 'focus' | 'foreground') => {
            const current = optionsRef.current
            const generation = passGeneration.current
            const passGroup = groupOf(current)
            if (!stillActive(generation, passGroup)) {
                return
            }
            const counters: PassCounters = { jobs: [] }
            const startedAt = Date.now()
            const visible = visibleOf(current)
            const age = maxAgeSeconds(
                visible.map((item) => item.snapshot()),
                serverNow()
            )
            void refetchLists(RECHECK_MS)
            if (current.container) {
                const readAt = current.container.readAt()
                const shouldRead =
                    trigger === 'foreground' ? readFloorPassed(readAt) : !readAt || Date.now() - readAt >= RECHECK_MS
                const containerRead = shouldRead ? await readContainer(counters, current.container) : null
                if (!stillActive(generation, passGroup)) {
                    return
                }
                const latest = optionsRef.current
                const now = serverNow()
                const canRefresh = trigger === 'foreground' && canRefreshDashboard(latest, containerRead, now)
                for (const item of visibleOf(latest)) {
                    if (!drawable(item)) {
                        continue
                    }
                    const mode = dashboardReadMode(item.snapshot(), canRefresh, now)
                    if (mode) {
                        send(counters, item.key, item.family, mode, item.read)
                    }
                }
            } else {
                for (const item of visible) {
                    if (drawable(item) && (item.openDue?.() ?? isDue(item.snapshot()))) {
                        send(counters, item.key, item.family, 'blocking', item.read)
                    }
                }
            }
            report(current.screen, trigger, await Promise.all(counters.jobs), startedAt, age, null)
        },
        [readContainer, refetchLists, report, send, stillActive]
    )

    const pullPass = useCallback(async () => {
        const current = optionsRef.current
        if (!current.enabled || !isFocusedRef.current) {
            return
        }
        const counters: PassCounters = { jobs: [] }
        const startedAt = Date.now()
        const generation = passGeneration.current
        const passGroup = groupOf(current)
        const age = maxAgeSeconds(
            visibleOf(current).map((item) => item.snapshot()),
            serverNow()
        )
        const listReads = refetchLists(0)
        if (current.container) {
            await readContainer(counters, current.container, true)
        }
        if (!stillActive(generation, passGroup)) {
            const [results] = await Promise.all([Promise.all(counters.jobs), listReads])
            report(current.screen, 'pull', results, startedAt, age, null)
            return
        }
        const latest = optionsRef.current
        const now = serverNow()
        const blocked = blockedFor(latest, now)
        for (const item of visibleOf(latest)) {
            const snapshot = item.snapshot()
            if (drawable(item) && !blocked.blocked && isEligible(snapshot, now)) {
                send(counters, item.key, item.family, 'force_blocking', item.read, true)
            } else if (drawable(item) && !hasGoodValue(snapshot)) {
                send(counters, item.key, item.family, 'blocking', item.read, true)
            } else if (!latest.container) {
                send(counters, item.key, item.family, item.windowMode, item.read, true)
            }
        }
        const [results] = await Promise.all([Promise.all(counters.jobs), listReads])
        const settledStatus = visibleStatus(optionsRef.current, false)
        const hintShown =
            current.screen === 'dashboard' &&
            stillActive(generation, passGroup) &&
            results.length > 0 &&
            results.every((result) => result.status === 'ok' && !result.forced) &&
            !(settledStatus.kind === 'age' && settledStatus.failed)
        if (hintShown) {
            setHint({ text: refreshHintText(blocked.until), generation })
        }
        report(current.screen, 'pull', results, startedAt, age, blocked, hintShown)
    }, [readContainer, refetchLists, report, send, stillActive])

    // First paint and items that come into view. A container (dashboard) read goes first when its key is new.
    const seen = useRef(new Set<string>())
    const seenGroup = useRef(group)
    const containerKey = useRef<string | null>(null)
    const itemKeys = options.items.map((item) => item.key).join('|')
    const lastItemKeys = useRef(itemKeys)
    const visibleKeyList = options.visibleKeys ? [...options.visibleKeys].sort().join('|') : '*'
    // biome-ignore lint/correctness/useExhaustiveDependencies: the key strings stand for the items, read through the ref.
    useEffect(() => {
        const current = optionsRef.current
        if (lastItemKeys.current !== itemKeys) {
            lastItemKeys.current = itemKeys
            const keys = new Set(current.items.map((item) => item.key))
            for (const key of seen.current) {
                if (!keys.has(key)) {
                    seen.current.delete(key)
                }
            }
            for (const key of itemReads.current.keys()) {
                if (!keys.has(key)) {
                    itemReads.current.delete(key)
                }
            }
            if (current.container) {
                keys.add(current.container.key)
            }
            viewsQueue.leave(group, keys)
        }
        if (!enabled || !isFocused) {
            if (!enabled) recoverOnEnable.current = true
            seen.current.clear()
            containerKey.current = null
            return
        }
        const counters: PassCounters = { jobs: [] }
        if (seenGroup.current !== groupOf(current)) {
            // Leaving a range dropped its queued reads, so coming back to it checks its items again.
            seenGroup.current = groupOf(current)
            seen.current.clear()
            itemReads.current.clear()
        }
        let containerOpened = false
        if (current.container && containerKey.current !== current.container.key) {
            containerKey.current = current.container.key
            containerOpened = true
            if (readFloorPassed(current.container.readAt())) {
                void readContainer(counters, current.container)
            } else {
                containerReading.current = null
            }
        }
        const fresh = visibleOf(current).filter((item) => !seen.current.has(item.key))
        for (const item of fresh) {
            seen.current.add(item.key)
        }
        if (!containerOpened && fresh.length === 0) {
            return
        }
        const trigger: PassTrigger = pendingRangeTrigger.current ? 'range' : 'open'
        pendingRangeTrigger.current = false
        const recovering = recoverOnEnable.current
        recoverOnEnable.current = false
        void openItems(fresh, trigger, counters, passGeneration.current, group, recovering)
    }, [enabled, isFocused, group, itemKeys, visibleKeyList, options.container?.key, openItems, readContainer])

    // Screen focus after the first one, which is the mount. Leaving drops what only this screen queued.
    const focusedBefore = useRef(false)
    useFocusEffect(
        useCallback(() => {
            if (focusedBefore.current) {
                void focusPass('focus')
            }
            focusedBefore.current = true
            return () => {
                passGeneration.current += 1
                const leavingGroup = groupOf(optionsRef.current)
                dashboardOpenGroup.current = leavingGroup
                viewsQueue.leave(leavingGroup)
            }
        }, [focusPass])
    )

    // App foreground after a minute or more in the background, while this screen is the focused one.
    useEffect(() => {
        let backgroundAt: number | null = null
        return focusManager.subscribe((focused) => {
            if (!focused) {
                backgroundAt = Date.now()
                return
            }
            if (backgroundAt !== null && Date.now() - backgroundAt >= 60_000 && isFocusedRef.current) {
                void focusPass('foreground')
            }
            backgroundAt = null
        })
    }, [focusPass])

    // A new range, and unmount, drop the queued reads of the range on screen until now. The current range goes first.
    useEffect(() => () => viewsQueue.leave(group), [group])

    const blocked = enabled ? blockedFor(options) : blockedState({ snapshots: [] })

    const onPull = useCallback((): void => {
        if (!optionsRef.current.enabled || refreshInFlight.current) {
            return
        }
        refreshInFlight.current = true
        setHint(null)
        setPulling(true)
        void Promise.allSettled([pullPass(), sleep(REFRESH_MIN_MS)]).then(() => {
            refreshInFlight.current = false
            setPulling(false)
        })
    }, [pullPass])

    const refreshItem = useCallback(
        (key: string): boolean => {
            const current = optionsRef.current
            const item = current.items.find((candidate) => candidate.key === key)
            if (!item || !current.enabled) {
                return false
            }
            const snapshot = item.snapshot()
            const mode: RefreshMode =
                drawable(item) && !blockedFor(current).blocked && isEligible(snapshot)
                    ? 'force_blocking'
                    : drawable(item) && !hasGoodValue(snapshot)
                      ? 'blocking'
                      : item.windowMode
            const job = viewsQueue.enqueue({
                key: item.key,
                family: item.family,
                group: groupOf(current),
                mode,
                run: item.read,
                userRetry: true,
            })
            itemReads.current.set(item.key, job)
            void job.then((result) => recordEmptyFailure(item.key, result, () => hasGoodValue(item.snapshot())))
            return true
        },
        [recordEmptyFailure]
    )

    const retry = useCallback(() => {
        const current = optionsRef.current
        if (!current.enabled) {
            return
        }
        const counters: PassCounters = { jobs: [] }
        if (current.container) {
            // When the dashboard arrives, its tiles are new items, so the open path reads them.
            void readContainer(counters, current.container, true)
            return
        }
        for (const item of visibleOf(current)) {
            if (drawable(item) && !hasGoodValue(item.snapshot())) {
                send(counters, item.key, item.family, 'blocking', item.read, true)
            }
        }
    }, [readContainer, send])

    return {
        status: enabled ? visibleStatus(options, busy) : { kind: 'hidden', text: null },
        busy,
        hint: hint && hint.generation === passGeneration.current && enabled && isFocused ? hint.text : null,
        blocked,
        pulling,
        onPull,
        refreshItem,
        retry,
    }
}

export type { ReadResult, RefreshMode } from './refreshQueue'
