import { Monaco } from '@monaco-editor/react'
import { useActions, useValues } from 'kea'
import type { editor as importedEditor } from 'monaco-editor'
import { memo, useEffect, useRef } from 'react'

import { ResizablePanel, ResizablePanelGroup, cn } from '@posthog/quill'

import { QuillResizableHandle } from 'lib/components/QuillResizer/QuillResizableHandle'
import { useResizeObserver } from 'lib/hooks/useResizeObserver'
import { QuillSurfaceContext } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { OutputPane } from 'scenes/data-warehouse/editor/OutputPane'
import { QUILL_OUTPUT_SURFACE } from 'scenes/data-warehouse/editor/quillOutputSurface'
import { sqlEditorLogic } from 'scenes/data-warehouse/editor/sqlEditorLogic'
import { useExecuteSqlToolBridge } from 'scenes/data-warehouse/editor/useExecuteSqlToolBridge'
import { useQueryPaneProps } from 'scenes/data-warehouse/editor/useQueryPaneProps'

import { NewVariableModal } from '~/queries/nodes/DataVisualization/Components/Variables/NewVariableModal'

import { VimrcModal } from 'products/data_warehouse/frontend/shared/components/VimrcModal'

import { QuillQueryPane } from './QuillQueryPane'
import { QuillQueryToolbar } from './QuillQueryToolbar'
import { QuillSqlEditorInspector } from './QuillSqlEditorInspector'
import { sqlEditorLayoutLogic } from './sqlEditorLayoutLogic'

/**
 * Below this width the side panel would squeeze the query and results too far, so it floats over
 * them instead of taking a column. A 1280px laptop with PostHog AI docked leaves about 700px here.
 */
const DOCKED_INSPECTOR_MIN_WORKSPACE_WIDTH = 760

// The workspace renders on every keystroke, because the query pane reads the query text. The
// results pane doesn't depend on it, so memo keeps the grid and chart off that path.
const WorkspaceResults = memo(function WorkspaceResults({ tabId }: { tabId: string }): JSX.Element | null {
    const { finishedLoading } = useValues(sqlEditorLogic)
    // The logic sets finishedLoading while a tab tears down, and the pane must not render against it.
    return finishedLoading ? null : <OutputPane tabId={tabId} surface={QUILL_OUTPUT_SURFACE} />
})

export interface QuillSqlEditorWorkspaceProps {
    tabId: string
    onSetMonacoAndEditor: (monaco: Monaco, editor: importedEditor.IStandaloneCodeEditor) => void
}

const INSPECTOR_DEFAULT_SIZE = '18rem'

interface InspectorPanelHandle {
    collapse: () => void
    resize: (size: string) => void
    isCollapsed: () => boolean
}

// Panels default to `overflow: auto`. The editor and results size themselves to the panel and scroll inside,
// so a panel scrollbar only shows for a frame mid-resize, narrows the panel, and makes Monaco relayout in a loop.
const CLIP_PANEL = { overflow: 'hidden' } as const

export function QuillSqlEditorWorkspace({ tabId, onSetMonacoAndEditor }: QuillSqlEditorWorkspaceProps): JSX.Element {
    const codeEditorKey = `hogql-editor-${tabId}`
    const { layout, workspaceSizes, editorSizes, inspectorOverlayOpen, inspectorWidth } =
        useValues(sqlEditorLayoutLogic)
    const { setWorkspaceSizes, setEditorSizes, setInspectorOverlayOpen, setInspectorOpen, setInspectorDocked } =
        useActions(sqlEditorLayoutLogic)
    const queryPaneProps = useQueryPaneProps({ tabId, codeEditorKey, onSetMonacoAndEditor })
    useExecuteSqlToolBridge(tabId, true)

    const workspaceRef = useRef<HTMLDivElement>(null)
    const inspectorPanelRef = useRef<InspectorPanelHandle | null>(null)
    const { width = Infinity } = useResizeObserver({ ref: workspaceRef })
    const docked = width >= DOCKED_INSPECTOR_MIN_WORKSPACE_WIDTH
    const inspectorOpen = layout.inspector.open
    const inspectorOnLeft = layout.inspector.side === 'left'

    useEffect(() => setInspectorDocked(docked), [docked, setInspectorDocked])

    // The docked panel stays mounted while closed, collapsed to zero, so the toggle and a drag share
    // one state: a drag past the minimum collapses it, and pulling back before release reopens it.
    useEffect(() => {
        const panel = inspectorPanelRef.current
        if (!panel || panel.isCollapsed() !== inspectorOpen) {
            return
        }
        if (inspectorOpen) {
            panel.resize(inspectorWidth ? `${inspectorWidth}%` : INSPECTOR_DEFAULT_SIZE)
        } else {
            panel.collapse()
        }
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [inspectorOpen, docked, inspectorOnLeft])

    const inspectorRegion = docked
        ? [
              <QuillResizableHandle
                  key="inspector-handle"
                  groupOrientation="horizontal"
                  tooltipSide={inspectorOnLeft ? 'inline-end' : 'inline-start'}
                  aria-label="Resize side panel"
                  data-attr="sql-editor-inspector-resize"
              />,
              <ResizablePanel
                  key="inspector"
                  id="inspector"
                  defaultSize={INSPECTOR_DEFAULT_SIZE}
                  minSize="14rem"
                  maxSize="40%"
                  collapsible
                  collapsedSize={0}
                  panelRef={(handle) => {
                      inspectorPanelRef.current = handle
                  }}
              >
                  <QuillSqlEditorInspector tabId={tabId} />
              </ResizablePanel>,
          ]
        : []

    const resultsBelow = layout.results.placement === 'below'
    const queryAndResults = (
        <ResizablePanelGroup
            // A new id when the results move makes the group start from its defaults rather than
            // from sizes that belonged to the other orientation.
            key={layout.results.placement}
            orientation={resultsBelow ? 'vertical' : 'horizontal'}
            defaultLayout={editorSizes ?? undefined}
            onLayoutChanged={setEditorSizes}
        >
            <ResizablePanel id="query" defaultSize={40} minSize="6rem" style={CLIP_PANEL}>
                <QuillQueryPane {...queryPaneProps} />
            </ResizablePanel>
            <QuillResizableHandle
                groupOrientation={resultsBelow ? 'vertical' : 'horizontal'}
                tooltipSide={resultsBelow ? 'top' : 'inline-end'}
                aria-label="Resize results"
                data-attr="sql-editor-results-resize"
            />
            <ResizablePanel
                id="results"
                defaultSize={60}
                minSize="8rem"
                className="flex min-h-0 flex-col"
                style={CLIP_PANEL}
            >
                <WorkspaceResults tabId={tabId} />
            </ResizablePanel>
        </ResizablePanelGroup>
    )

    return (
        <QuillSurfaceContext.Provider value={true}>
            <div
                ref={workspaceRef}
                data-quill
                data-attr="editor-scene"
                className="@container/sql-workspace relative flex h-full min-h-0 w-full min-w-0 flex-col bg-background"
            >
                <QuillQueryToolbar codeEditorKey={codeEditorKey} inspectorDocked={docked} />
                <div className="relative min-h-0 flex-1">
                    <ResizablePanelGroup
                        key={`${layout.inspector.side}-${docked}`}
                        orientation="horizontal"
                        defaultLayout={workspaceSizes ?? undefined}
                        onLayoutChanged={(sizes) => {
                            setWorkspaceSizes(sizes)
                            // Reported on release, so a drag that collapses the panel or pulls it back
                            // open lands in the toggle's state only once the pointer lets go.
                            if (docked && 'inspector' in sizes && sizes.inspector > 0 !== inspectorOpen) {
                                setInspectorOpen(sizes.inspector > 0)
                            }
                        }}
                    >
                        {inspectorOnLeft ? [...inspectorRegion].reverse() : null}
                        <ResizablePanel id="workspace" minSize="20rem" style={CLIP_PANEL}>
                            {queryAndResults}
                        </ResizablePanel>
                        {inspectorOnLeft ? null : inspectorRegion}
                    </ResizablePanelGroup>
                    {inspectorOverlayOpen && !docked ? (
                        <>
                            <button
                                type="button"
                                aria-label="Close side panel"
                                className="absolute inset-0 z-10 cursor-default bg-foreground/10"
                                onClick={() => setInspectorOverlayOpen(false)}
                            />
                            <div
                                className={cn(
                                    'absolute inset-y-0 z-20 w-80 max-w-full bg-background shadow-lg',
                                    inspectorOnLeft ? 'left-0 border-r' : 'right-0 border-l'
                                )}
                            >
                                <QuillSqlEditorInspector tabId={tabId} floating />
                            </div>
                        </>
                    ) : null}
                </div>
                <NewVariableModal />
                <VimrcModal editorKey={codeEditorKey} />
            </div>
        </QuillSurfaceContext.Provider>
    )
}
