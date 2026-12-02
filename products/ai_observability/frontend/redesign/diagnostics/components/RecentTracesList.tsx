import { LemonButton, LemonSkeleton } from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'

import type { TraceListItemApi, TracePreviewApi } from '../../../generated/api.schemas'
import { ListErrorState } from '../../lists/components/ListErrorState'
import type { CellLoads, TraceCellLoad } from '../../shared/cellLoads'
import { TraceCellValue } from '../../traces/components/TraceCellValue'
import { MISSING_REASON_LABELS } from '../../traces/components/TracePreviewCell'

/** When the trace did what the list is about, such as its latest call of a tool, and how many times. */
export interface RecentTraceMoment {
    at: string
    countLabel: string | null
}

export interface RecentTracesListProps {
    traces: TraceCellLoad<TraceListItemApi[]>
    previews: CellLoads<TracePreviewApi>
    /** What the list says when the read found no trace. */
    emptyMessage: string
    /** What a trace says when its input failed to load. */
    inputFailedMessage: string
    onRetry: () => void
    onOpenTrace: (trace: TraceListItemApi) => void
    /** The time a row shows instead of when its trace started. Null once read means the trace's start. */
    momentOf?: (trace: TraceListItemApi) => TraceCellLoad<RecentTraceMoment | null>
    /** The drawer's data-attr, which the list's controls suffix. */
    'data-attr': string
}

// The input is the customer's own prompt. ph-no-capture keeps it out of autocapture, copied text included, which
// ph-sensitive does not cover, and ph-mask masks it in session replay. A click on the text is not autocaptured.
function inputOf(preview: TraceCellLoad<TracePreviewApi> | undefined): JSX.Element | null {
    const value = preview?.status === 'ready' ? preview.value : null
    if (value?.input) {
        return <span className="ph-no-capture ph-mask min-w-0 truncate">{value.input}</span>
    }
    return value?.inputMissingReason ? (
        <span className="text-muted whitespace-nowrap">{MISSING_REASON_LABELS[value.inputMissingReason]}</span>
    ) : null
}

function TraceMomentLabel({
    trace,
    moment,
}: {
    trace: TraceListItemApi
    moment: TraceCellLoad<RecentTraceMoment | null> | null
}): JSX.Element {
    if (moment && moment.status !== 'ready') {
        return (
            <span className="shrink-0">
                <TraceCellValue status={moment.status} skeletonWidth="w-16">
                    {null}
                </TraceCellValue>
            </span>
        )
    }
    const shown = moment?.value ?? null
    return (
        <span className="flex shrink-0 items-center gap-2 text-xs text-secondary">
            {shown?.countLabel ? <span className="tabular-nums">{shown.countLabel}</span> : null}
            <TZLabel time={shown?.at ?? trace.createdAt} showPopover={false} />
        </span>
    )
}

export function RecentTracesList({
    traces,
    previews,
    emptyMessage,
    inputFailedMessage,
    onRetry,
    onOpenTrace,
    momentOf,
    'data-attr': dataAttr,
}: RecentTracesListProps): JSX.Element {
    if (traces.status === 'loading') {
        return <LemonSkeleton repeat={5} className="h-8" />
    }
    if (traces.status === 'error') {
        return (
            <ListErrorState
                title="Could not load recent traces"
                description="Try again. If it keeps happening, contact support."
                retry={{ onClick: onRetry, 'data-attr': `${dataAttr}-recent-traces-retry` }}
            />
        )
    }
    if (traces.value.length === 0) {
        return <p className="m-0 text-secondary">{emptyMessage}</p>
    }
    return (
        <ul className="m-0 flex list-none flex-col gap-1 p-0">
            {traces.value.map((trace) => (
                <li key={trace.id}>
                    <LemonButton
                        fullWidth
                        size="small"
                        onClick={() => onOpenTrace(trace)}
                        data-attr={`${dataAttr}-recent-trace`}
                    >
                        <span className="flex w-full min-w-0 items-center justify-between gap-3 font-normal">
                            <TraceCellValue
                                status={previews.get(trace.id)?.status ?? 'loading'}
                                skeletonWidth="w-32"
                                failedMessage={inputFailedMessage}
                            >
                                {inputOf(previews.get(trace.id))}
                            </TraceCellValue>
                            <TraceMomentLabel trace={trace} moment={momentOf?.(trace) ?? null} />
                        </span>
                    </LemonButton>
                </li>
            ))}
        </ul>
    )
}
