import type { MouseEvent } from 'react'

import { ViewTraceButton } from 'lib/components/ViewTraceButton/ViewTraceButton'

export interface OpenDistributedTraceButtonProps {
    traceId: string
    /** Opens the trace on this span. */
    spanId?: string | null
    /** Opens the trace in place. When it does not prevent the default, the link navigates to Tracing. */
    onOpen: (event: MouseEvent) => void
    'data-attr': string
    size?: 'xsmall' | 'small'
}

export function OpenDistributedTraceButton({
    traceId,
    spanId,
    onOpen,
    'data-attr': dataAttr,
    size = 'small',
}: OpenDistributedTraceButtonProps): JSX.Element | null {
    return (
        <ViewTraceButton
            traceId={traceId}
            spanId={spanId}
            label="Open distributed trace"
            type="secondary"
            size={size}
            data-attr={dataAttr}
            onClick={onOpen}
        />
    )
}
