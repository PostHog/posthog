import { useActions, useValues } from 'kea'

import { IconCheck, IconX } from '@posthog/icons'
import { Spinner } from '@posthog/lemon-ui'

import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { Resizer } from 'lib/lemon-ui/Resizer/Resizer'
import { cn } from 'lib/utils/css-classes'

import { editorSizingLogic } from './editorSizingLogic'
import { QueryPaneEditor, QueryPaneEditorProps, useQueryPaneLoading } from './QueryPaneEditor'
import { sqlEditorLogic } from './sqlEditorLogic'

export function QueryPane({
    constrainHeight,
    ...props
}: QueryPaneEditorProps & { constrainHeight?: boolean }): JSX.Element {
    const { queryPaneHeight, queryPaneDesiredSize, queryPaneResizerProps } = useValues(editorSizingLogic)
    const { onAcceptSuggestedQueryInput, onRejectSuggestedQueryInput } = useActions(sqlEditorLogic)
    const { acceptText, rejectText, diffShowRunButton } = useValues(sqlEditorLogic)
    const queryLoading = useQueryPaneLoading(props.queryInput)
    // Without an output pane beneath it the editor owns its column, so it takes whatever height the
    // database tree gives the row rather than leaving dead space next to the schema list.
    const fillsColumn = constrainHeight === false
    const editor = <QueryPaneEditor {...props} theme="default" />

    return (
        <>
            <div
                // No min-h-0 here: Tailwind runs with `important`, so the utility would beat the
                // inline min-height that keeps the editor readable when the tree is closed.
                className={cn('relative flex flex-row w-full bg-primary', fillsColumn && 'flex-1')}
                // eslint-disable-next-line react/forbid-dom-props
                style={{
                    height: fillsColumn ? undefined : `${queryPaneHeight}px`,
                    minHeight: fillsColumn ? `${queryPaneHeight}px` : undefined,
                    maxHeight: !fillsColumn && queryPaneDesiredSize === null ? '35%' : undefined,
                }}
                ref={queryPaneResizerProps.containerRef}
            >
                {/* AutoSizer hands the editor a px width, and a flex item cannot shrink below its content
                    without min-w-0, so the pane would keep the widest width it was ever given. */}
                <div className="relative flex flex-col w-full min-h-0 min-w-0">
                    {/*
                     * A notebook cell puts this pane in a container that the browser sizes from
                     * its content. The pane is a flex item there, so the editor inside it sets
                     * the floor the pane can reach. Monaco reports the height it already has, so
                     * a drag could only make the pane taller. The editor leaves the flow here so
                     * that `queryPaneHeight` alone sets the height.
                     */}
                    <div
                        className={cn('flex-1 min-h-0', fillsColumn && 'absolute inset-0')}
                        data-attr="hogql-query-editor"
                    >
                        {editor}
                    </div>
                    {queryLoading && (
                        <div
                            className="absolute inset-0 z-10 flex items-center justify-center gap-2 bg-primary"
                            role="status"
                        >
                            <Spinner />
                            <span>Loading query…</span>
                        </div>
                    )}
                    {props.originalValue !== undefined && (
                        <div
                            className="absolute flex gap-1 bg-bg-light rounded border py-1 px-1.5 z-10 left-1/2 -translate-x-1/2 bottom-4 whitespace-nowrap"
                            // eslint-disable-next-line react/forbid-dom-props
                            style={{ boxShadow: '0 4px 12px rgba(0, 0, 0, 0.15)' }}
                        >
                            {!!diffShowRunButton && (
                                <LemonButton
                                    type="primary"
                                    icon={<IconCheck color="var(--success)" />}
                                    onClick={() => {
                                        onAcceptSuggestedQueryInput(true)
                                    }}
                                    tooltipPlacement="top"
                                    size="small"
                                >
                                    {acceptText} & run
                                </LemonButton>
                            )}
                            <LemonButton
                                type="tertiary"
                                icon={<IconCheck color="var(--success)" />}
                                onClick={() => {
                                    onAcceptSuggestedQueryInput()
                                }}
                                tooltipPlacement="top"
                                size="small"
                            >
                                {acceptText}
                            </LemonButton>
                            <LemonButton
                                status="danger"
                                icon={<IconX />}
                                onClick={() => {
                                    onRejectSuggestedQueryInput()
                                }}
                                tooltipPlacement="top"
                                size="small"
                            >
                                {rejectText}
                            </LemonButton>
                        </div>
                    )}
                </div>
                <Resizer {...queryPaneResizerProps} />
            </div>
        </>
    )
}
