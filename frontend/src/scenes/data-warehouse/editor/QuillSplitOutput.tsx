import { useValues } from 'kea'
import { useRef } from 'react'

import { ResizableHandle, ResizablePanel, ResizablePanelGroup } from '@posthog/quill'

import { useResizeObserver } from 'lib/hooks/useResizeObserver'

import { dataNodeLogic } from '~/queries/nodes/DataNode/dataNodeLogic'
import { dataVisualizationLogic } from '~/queries/nodes/DataVisualization/dataVisualizationLogic'

import { OutputTab } from './outputPaneLogic'
import { QuillOutputEmptyState } from './QuillOutputEmptyState'
import { sqlEditorLogic } from './sqlEditorLogic'

// Below this width the panes stack, matching the Lemon pane's @max-[48rem]/sql-output breakpoint.
const SIDE_BY_SIDE_MIN_WIDTH = 768
// Panels default to `overflow: auto`; both panes scroll inside themselves.
const CLIP_PANEL = { overflow: 'hidden' } as const

/**
 * The results and the chart side by side (stacked when narrow) in the quill editor, with a handle between
 * them. Without rows to show, both panes would repeat one state (not run yet, loading, an error, no rows),
 * so that state renders once instead.
 */
export function QuillSplitOutput({
    renderContent,
}: {
    renderContent: (tab: OutputTab.Results | OutputTab.Visualization) => JSX.Element
}): JSX.Element {
    const { response, responseError, responseLoading } = useValues(dataNodeLogic)
    const { insightLoading, singleStatement } = useValues(sqlEditorLogic)
    const { queryCancelled } = useValues(dataVisualizationLogic)
    const containerRef = useRef<HTMLDivElement>(null)
    const { width = Infinity } = useResizeObserver({ ref: containerRef })
    const orientation = width >= SIDE_BY_SIDE_MIN_WIDTH ? 'horizontal' : 'vertical'

    const busyOrFailed = !!responseError || responseLoading || insightLoading || queryCancelled
    const hasRows = !busyOrFailed && !!response && 'results' in response && (response.results?.length ?? 0) > 0

    return (
        // The container stays mounted across states so its width is measured before the panes first show.
        <div ref={containerRef} className="relative flex min-h-0 flex-1">
            {!response && !busyOrFailed ? (
                <QuillOutputEmptyState kind="both" singleStatement={!!singleStatement} />
            ) : !hasRows ? (
                renderContent(OutputTab.Results)
            ) : (
                <ResizablePanelGroup
                    // A new group when the orientation flips, so it starts from its defaults rather than the other axis's sizes.
                    key={orientation}
                    orientation={orientation}
                >
                    <ResizablePanel id="split-results" defaultSize={50} minSize="8rem" style={CLIP_PANEL}>
                        <div className="relative flex h-full min-h-0 flex-col">{renderContent(OutputTab.Results)}</div>
                    </ResizablePanel>
                    <ResizableHandle withHandle />
                    <ResizablePanel id="split-chart" defaultSize={50} minSize="8rem" style={CLIP_PANEL}>
                        <div className="relative flex h-full min-h-0 flex-col bg-card">
                            {renderContent(OutputTab.Visualization)}
                        </div>
                    </ResizablePanel>
                </ResizablePanelGroup>
            )}
        </div>
    )
}
