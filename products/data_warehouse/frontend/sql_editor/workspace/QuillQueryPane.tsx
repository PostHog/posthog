import { useActions, useValues } from 'kea'

import { IconCheck, IconX } from '@posthog/icons'
import { Button, Spinner, Text } from '@posthog/quill'

import {
    QueryPaneEditor,
    QueryPaneEditorProps,
    useQueryPaneLoading,
} from 'scenes/data-warehouse/editor/QueryPaneEditor'
import { sqlEditorLogic } from 'scenes/data-warehouse/editor/sqlEditorLogic'

export function QuillQueryPane(props: QueryPaneEditorProps): JSX.Element {
    const { onAcceptSuggestedQueryInput, onRejectSuggestedQueryInput } = useActions(sqlEditorLogic)
    const { acceptText, rejectText, diffShowRunButton } = useValues(sqlEditorLogic)
    const queryLoading = useQueryPaneLoading(props.queryInput)

    return (
        <div className="relative flex h-full min-h-0 w-full min-w-0 flex-col bg-card">
            <div className="absolute inset-0" data-attr="hogql-query-editor">
                <QueryPaneEditor {...props} theme="quill" />
            </div>
            {queryLoading ? (
                <div className="absolute inset-0 z-10 flex items-center justify-center gap-2 bg-card" role="status">
                    <Spinner />
                    <Text size="xs" className="m-0">
                        Loading query…
                    </Text>
                </div>
            ) : null}
            {props.originalValue !== undefined ? (
                <div className="absolute bottom-4 left-1/2 z-10 flex -translate-x-1/2 gap-1 rounded-lg border bg-card p-1 whitespace-nowrap shadow-md">
                    {diffShowRunButton ? (
                        <Button variant="outline" onClick={() => onAcceptSuggestedQueryInput(true)}>
                            <IconCheck />
                            {acceptText} & run
                        </Button>
                    ) : null}
                    <Button variant="outline" onClick={() => onAcceptSuggestedQueryInput()}>
                        <IconCheck />
                        {acceptText}
                    </Button>
                    <Button onClick={() => onRejectSuggestedQueryInput()}>
                        <IconX />
                        {rejectText}
                    </Button>
                </div>
            ) : null}
        </div>
    )
}
