import type { ToolTraceCallsApi } from '../../generated/api.schemas'
import type { RecentTraceMoment } from '../diagnostics/components/RecentTracesList'
import type { CellLoads, TraceCellLoad } from '../shared/cellLoads'
import type { ToolTraceSection } from './toolDrawerLogic'

/** When a trace of the section last called the tool or had it fail, and how many times when more than once. Null when
 * the trace has none in the range, so its row shows when the trace started. */
export function toolTraceMoment(calls: ToolTraceCallsApi, section: ToolTraceSection): RecentTraceMoment | null {
    const [at, count, noun] =
        section === 'failures'
            ? [calls.lastFailureAt, calls.failures, 'failures']
            : [calls.lastCallAt, calls.calls, 'calls']
    return at === null ? null : { at, countLabel: count > 1 ? `${count} ${noun}` : null }
}

export function toolTraceMomentLoad(
    traceCalls: CellLoads<ToolTraceCallsApi>,
    traceId: string,
    section: ToolTraceSection
): TraceCellLoad<RecentTraceMoment | null> {
    const load = traceCalls.get(traceId)
    return load?.status === 'ready'
        ? { status: 'ready', value: toolTraceMoment(load.value, section) }
        : (load ?? { status: 'loading' })
}
