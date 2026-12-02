import { useValues } from 'kea'
import posthog from 'posthog-js'

import { Link } from '@posthog/lemon-ui'

import { useOnMountEffect } from 'lib/hooks/useOnMountEffect'

import { TRACING_DOCS_URL } from 'products/tracing/frontend/traceLinks'

import { exceptionCardLogic } from '../exceptionCardLogic'

export function TraceNotSampledNotice(): JSX.Element {
    const { issueId } = useValues(exceptionCardLogic)

    // pinned: analytics event name, renaming it breaks insights built on it
    useOnMountEffect(() => {
        posthog.capture('error_tracking_trace_tab_trace_not_sampled', { issue_id: issueId })
    })

    return (
        <div className="flex flex-col gap-1.5 p-4" data-attr="error-tracking-trace-tab-not-sampled">
            <span className="font-semibold">Trace not sampled</span>
            <p className="m-0">
                This exception has a trace ID, but your service did not sample this trace, so PostHog has no spans for
                it. To link more exceptions to their traces, raise the trace sample rate in your service.
            </p>
            <div className="text-xs">
                <Link to={TRACING_DOCS_URL} target="_blank" data-attr="error-tracking-trace-tab-not-sampled-docs">
                    Tracing docs
                </Link>
            </div>
        </div>
    )
}
