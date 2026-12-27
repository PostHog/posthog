import { ApiConfig, isAbortError } from 'lib/api'
import { urls } from 'scenes/urls'

import { aiObservabilityTracesPreviewsCreate } from '../../generated/api'
import type { TraceListItemApi, TracePreviewApi } from '../../generated/api.schemas'
import type { ListScopeKind } from '../lists/listScopes'
import { shellHref, shellLinkParams } from '../shell/shellNavigation'
import { withRawParams } from '../trace/rawSearchParam'
import { TRACE_DRAWER_PARAMS } from '../trace/traceDrawerRows'
import type { TraceListRow } from '../trace/traceListRows'
import type { LoadFailure } from '../trace/types'
import type { CellLoads, TraceCellLoad } from './cellLoads'
import { createCellReader } from './cellReader'
import { rangeTooLongDetail } from './rangeTooLong'
import { toLoadFailure } from './readOrFailure'

export const RECENT_TRACES_LIMIT = 5

// Another entity opens on its own, so a trace opened over the entity before it closes.
export const CLOSED_TRACE_DRAWER: Record<string, undefined> = Object.fromEntries(
    TRACE_DRAWER_PARAMS.map((name) => [name, undefined])
)

export interface PreviewReadActions {
    previewsRequested: (traceIds: string[]) => void
    previewsFailed: (traceIds: string[]) => void
    previewsLoaded: (items: TracePreviewApi[]) => void
}

/** `not_found` is an entity with nothing in the selection, which reading again cannot change, and `range_too_long` a
 * range the server refuses to read, which only a shorter range changes. */
export type DetailLoad<T> = TraceCellLoad<T> | { status: 'not_found' } | { status: 'range_too_long'; detail: string }

/**
 * The signal of a drawer read under `key`. The next read under the same key aborts it, as does `dispose(key)` and the
 * logic's unmount, so a superseded scan frees its query slot. A hidden tab keeps it going.
 */
export function replaceableRead(cache: Record<string, any>, key: string): AbortSignal {
    const controller = new AbortController()
    cache.disposables.add(() => () => controller.abort(), key, { pauseOnPageHidden: false })
    return controller.signal
}

// A read that is no longer the latest drops its answer and its failure, so neither lands over the newer one.
export async function latest<T>(read: Promise<T>, breakpoint: () => void): Promise<T> {
    return await read.finally(() => breakpoint())
}

export function readLoadOf<T>(value: T | null, failed: boolean): TraceCellLoad<T> {
    if (failed) {
        return { status: 'error' }
    }
    return value === null ? { status: 'loading' } : { status: 'ready', value }
}

export function detailLoadOf<T>(value: T | null, failure: LoadFailure | null): DetailLoad<T> {
    return failure === 'not_found' ? { status: 'not_found' } : readLoadOf(value, failure !== null)
}

export function traceRowOf(item: TraceListItemApi): TraceListRow {
    return {
        traceId: item.id,
        timestamp: item.createdAt,
        stepId: null,
        overview: item,
        defaultStepId: item.defaultNodeId ?? undefined,
    }
}

/**
 * The traces list scoped to an entity, in the same range, filters and test-account switch. A list's own view and
 * search pick its rows but do not change what a row counts, so the link drops the view and every `*_search` param and
 * shows every trace the row counts.
 */
export function scopedTracesHref(
    location: { pathname: string; search: string },
    searchParams: Record<string, unknown>,
    scope: { kind: ListScopeKind; value: string }
): string {
    const linkParams = Object.entries(shellLinkParams(withRawParams(searchParams, location.search)))
    return shellHref(urls.aiObservabilityTraces(), {
        ...Object.fromEntries(linkParams.filter(([name]) => name !== 'view' && !name.endsWith('_search'))),
        [scope.kind]: scope.value,
    })
}

/** Whether a failed read is one to report: a range too long shows its own message, and neither nothing found nor an
 * aborted read is a failure. */
export function isReportedFailure(errorObject: unknown): boolean {
    return (
        !isAbortError(errorObject) &&
        toLoadFailure(errorObject) === 'failed' &&
        rangeTooLongDetail(errorObject) === null
    )
}

/** The traces whose preview is neither read nor in flight, so a failed one is read again, and so is one whose input
 * timed out, which a later read can still get. */
export function tracesToPreview(traces: TraceListItemApi[], previews: CellLoads<TracePreviewApi>): string[] {
    return traces
        .map((trace) => trace.id)
        .filter((id) => {
            const preview = previews.get(id)
            if (preview?.status === 'ready') {
                return preview.value.inputMissingReason === 'timed_out'
            }
            return preview?.status !== 'loading'
        })
}

/**
 * Reads the previews of the traces that have none yet or whose read failed, for every list of traces a drawer shows.
 * A preview belongs to its trace whatever list shows it, so lists that share a trace share its read.
 */
export function createPreviewReader(
    cache: Record<string, any>,
    actions: PreviewReadActions
): (traces: TraceListItemApi[], previews: CellLoads<TracePreviewApi>) => Promise<void> {
    const readCells = createCellReader<string, 'previews', TracePreviewApi>({
        cache,
        idOf: (traceId) => traceId,
        itemIdOf: (preview) => preview.traceId,
        requested: (_read, traceIds) => actions.previewsRequested(traceIds),
        failed: (_read, traceIds) => actions.previewsFailed(traceIds),
    })
    return (traces, previews) =>
        readCells(
            'previews',
            tracesToPreview(traces, previews),
            (traceIds) =>
                aiObservabilityTracesPreviewsCreate(String(ApiConfig.getCurrentProjectId()), { trace_ids: traceIds }),
            actions.previewsLoaded
        )
}
