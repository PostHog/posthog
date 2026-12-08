import { ElapsedTime } from '~/queries/nodes/DataNode/ElapsedTime'
import { QuillQueryExecutionDetails } from '~/queries/nodes/DataNode/QuillQueryExecutionDetails'
import type { HogQLQueryResponse } from '~/queries/schema/schema-general'

import { QuillOutputSummary } from './QuillOutputSummary'

/** The results pane's status bar in the quill editor: what loaded and when, then how the query ran. */
export function QuillOutputFooter({
    response,
    speedTips,
}: {
    /** The response to summarize, or undefined while there is none to show. */
    response: HogQLQueryResponse | undefined
    speedTips: JSX.Element
}): JSX.Element {
    return (
        <div className="box-content flex min-h-6 flex-wrap items-center justify-between gap-x-4 border-t px-2 text-xs text-muted-foreground">
            <div className="flex min-h-4 flex-wrap items-center gap-x-4">
                {response ? <QuillOutputSummary localResponse={response} /> : null}
            </div>
            <div className="flex items-center gap-2">
                {speedTips}
                <ElapsedTime />
                <QuillQueryExecutionDetails />
            </div>
        </div>
    )
}
