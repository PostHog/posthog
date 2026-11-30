import { useValues } from 'kea'

import { useOpenTraceDialog } from 'products/tracing/frontend/components/TraceDialog/useOpenTraceDialog'

import type { TraceNodeApi } from '../../../generated/api.schemas'
import { OpenDistributedTraceButton } from '../components/OpenDistributedTraceButton'
import { traceDistributedTraceLogic } from '../traceDistributedTraceLogic'
import { TraceViewLogicProps } from '../traceViewLogic'

export interface StepDistributedTraceHostProps extends TraceViewLogicProps {
    node: TraceNodeApi
}

export function StepDistributedTraceHost({
    traceId,
    timestampHint,
    node,
}: StepDistributedTraceHostProps): JSX.Element | null {
    const { storedTraceIdSet } = useValues(traceDistributedTraceLogic({ traceId, timestampHint }))
    const openTraceDialog = useOpenTraceDialog()
    const { distributedTraceId, distributedSpanId } = node

    if (!distributedTraceId || !storedTraceIdSet.has(distributedTraceId)) {
        return null
    }
    return (
        <OpenDistributedTraceButton
            traceId={distributedTraceId}
            spanId={distributedSpanId}
            data-attr="trace-view-step-open-distributed-trace"
            onOpen={(event) =>
                openTraceDialog(
                    event,
                    { traceId: distributedTraceId, spanId: distributedSpanId },
                    { entryPoint: 'ai_trace_step' }
                )
            }
        />
    )
}
