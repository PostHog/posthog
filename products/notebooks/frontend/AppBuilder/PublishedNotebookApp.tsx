import './NotebookAppBuilder.scss'

import { useActions, useValues } from 'kea'
import { router } from 'kea-router'
import posthog from 'posthog-js'
import { useId, useMemo, useRef, useState } from 'react'

import { LemonBanner, LemonTabs, Spinner } from '@posthog/lemon-ui'
import { Button, Callout, CalloutActions, CalloutContent, CalloutDescription, Skeleton } from '@posthog/quill'

import { ApiConfig } from 'lib/api'
import { lemonToast } from 'lib/lemon-ui/LemonToast'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { cn } from 'lib/utils/css-classes'
import { isChunkLoadError } from 'lib/utils/isChunkLoadError'
import { objectsEqual } from 'lib/utils/objects'
import { reloadAfterChunkLoadError } from 'lib/utils/stableChunks'
import { urls } from 'scenes/urls'

import type { NotebookAppReleaseApi } from '../generated/api.schemas'
import { WidgetFrameSessionContext } from '../NotebookNodeGeneratedWidget/widgetFrameSession'
import { NotebookAppOutputControlsContext } from './NotebookAppBlock'
import { NotebookAppQueryChoicesContext, queryChoices, sqlChoiceSource } from './notebookAppChoices'
import { appSourceCells } from './notebookAppLayout'
import { savedQueryResult } from './notebookAppPublishedResults'
import { resolveAppSelection } from './notebookAppSelection'
import { NotebookAppTableCanvas } from './NotebookAppTableCanvas'
import { notebookAppViewerLogic, type ViewerProps } from './notebookAppViewerLogic'
import { PublishedNotebookAppControls } from './PublishedNotebookAppControls'
import { PublishedNotebookQuery } from './PublishedNotebookQuery'
import { QuillPublishedNotebookAppIntro } from './QuillPublishedNotebookAppIntro'
import { ViewerComputeControls, ViewerComputeResult } from './ViewerComputeCell'
import { viewerWidgetSession } from './viewerWidgetFrames'

export default function PublishedNotebookApp({
    shortId,
    initialInputs,
    initialTab,
    draft,
}: {
    shortId: string
    initialInputs?: unknown
    initialTab?: unknown
    draft?: NotebookAppReleaseApi
}): JSX.Element {
    const project = String(ApiConfig.getCurrentTeamId())
    const sessionId = useId()
    const viewer = { project, shortId, sessionId, initialInputs, draft }
    const logic = notebookAppViewerLogic(viewer)
    const { release, releaseFailed: failed } = useValues(logic)
    const { loadRelease } = useActions(logic)
    const quillSurface = useQuillSurface()
    if (failed) {
        if (quillSurface) {
            return (
                <div data-quill>
                    <Callout tone="warning">
                        <CalloutContent>
                            <CalloutDescription>
                                Could not open the app. Check that you have access and try again.
                            </CalloutDescription>
                        </CalloutContent>
                        <CalloutActions>
                            <Button variant="outline" onClick={loadRelease}>
                                Retry
                            </Button>
                        </CalloutActions>
                    </Callout>
                </div>
            )
        }
        return (
            <LemonBanner type="warning" action={{ children: 'Retry', onClick: loadRelease }}>
                Could not open the app. Check that you have access and try again.
            </LemonBanner>
        )
    }
    if (!release) {
        return quillSurface ? (
            <div data-quill className="flex flex-col gap-4 py-4" aria-busy aria-label="Loading app">
                <Skeleton className="h-8 w-64" />
                <Skeleton className="h-64 w-full" />
            </div>
        ) : (
            <Spinner />
        )
    }
    return (
        <NotebookAppOutputControlsContext.Provider
            value={(cell) =>
                cell.type === 'component' && (cell.tagName === 'PythonV2' || cell.tagName === 'SQLV2') ? (
                    <ViewerComputeControls viewer={viewer} cell={cell} />
                ) : undefined
            }
        >
            <AppSession key={release.revision} viewer={viewer} release={release} initialTab={initialTab} />
        </NotebookAppOutputControlsContext.Provider>
    )
}

function AppSession({
    viewer,
    release,
    initialTab,
}: {
    viewer: ViewerProps
    release: NotebookAppReleaseApi
    initialTab?: unknown
}): JSX.Element {
    const { shortId, sessionId } = viewer
    const { layout } = release
    const logic = notebookAppViewerLogic(viewer)
    const {
        variables,
        chartFilterVariables,
        results,
        privateCells,
        publishedResults,
        refreshFailed: error,
    } = useValues(logic)
    const { changeInput, changeInputs } = useActions(logic)
    const quillSurface = useQuillSurface()
    const cells = useMemo(() => appSourceCells(release.markdown), [release.markdown])
    const [activeTab, setActiveTab] = useState(
        layout.tabs.find((tab) => tab.id === initialTab)?.id ?? layout.tabs[0]?.id ?? ''
    )
    const selectionSequence = useRef(0)
    const chartInputFilters = Object.fromEntries(
        chartFilterVariables.map((v) => [
            v.name,
            (value: unknown) => {
                if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') {
                    changeInput(v.name, v.type === 'list' ? [String(value)] : value)
                }
            },
        ])
    )

    const showInputsNotice = !!(
        results?.variables.some(
            (variable) => !objectsEqual(variable.value, release.variables.find((v) => v.name === variable.name)?.value)
        ) &&
        layout.blocks.some(
            (block) =>
                block.kind === 'cell' &&
                block.display !== 'source' &&
                !results.outputs[block.node_id || ''] &&
                !Object.values(results.outputs).some((output) =>
                    output.widgetSlots.some((slot) => slot.node_id === block.node_id)
                )
        )
    )
    const controls = (
        <PublishedNotebookAppControls viewer={viewer} release={release} cells={cells} activeTab={activeTab} />
    )

    return (
        <main
            className={cn('NotebookAppBuilder mt-4', !layout.full_width && 'NotebookAppBuilder__page')}
            data-attr="notebook-app-builder"
        >
            {quillSurface ? (
                <QuillPublishedNotebookAppIntro
                    title={layout.title || release.title || 'Untitled app'}
                    layout={layout}
                    controls={controls}
                    showInputsNotice={showInputsNotice}
                    showError={!!error}
                    activeTab={activeTab}
                    setActiveTab={setActiveTab}
                />
            ) : (
                <>
                    <h1>{layout.title || release.title || 'Untitled app'}</h1>
                    {layout.description && <p>{layout.description}</p>}
                    {controls}
                    {showInputsNotice && (
                        <p className="text-secondary">
                            Filters update native SQL and its connected widgets. Run Python and connected queries to
                            apply your current inputs.
                        </p>
                    )}
                    {error && (
                        <LemonBanner type="error" className="mb-3">
                            Could not update results. The last available results are still shown. Try again or reload
                            the app for the latest version.
                        </LemonBanner>
                    )}
                    <LemonTabs
                        activeKey={activeTab}
                        onChange={setActiveTab}
                        tabs={layout.tabs.map((tab) => ({ key: tab.id, label: tab.title }))}
                    />
                </>
            )}
            <NotebookAppQueryChoicesContext.Provider
                value={(cell, column) => {
                    const attributes = sqlChoiceSource(cell)
                    if (!cell || !attributes) {
                        return null
                    }
                    const current = results?.outputs[cell.id]?.result
                    if (current) {
                        return queryChoices(current.columns, current.results, column, !!current.hasMore)
                    }
                    const saved = savedQueryResult(attributes, publishedResults[cell.id])
                    if (saved === 'unavailable') {
                        return saved
                    }
                    return saved && typeof saved === 'object'
                        ? queryChoices(saved.result.columns, saved.result.results, column, saved.rows !== 'complete')
                        : null
                }}
            >
                <WidgetFrameSessionContext.Provider
                    value={(nodeId, versionId) => viewerWidgetSession(results?.outputs ?? {}, nodeId, versionId)}
                >
                    <NotebookAppTableCanvas
                        layout={layout}
                        activeTab={activeTab}
                        cells={cells}
                        staleNodeIds={{}}
                        variables={variables}
                        editing={false}
                        selectedId={null}
                        canInteract
                        onInput={changeInputs}
                        renderOutput={(cell, block) => {
                            if (cell.type !== 'component') {
                                return undefined
                            }
                            const result = privateCells[cell.id]?.result
                            if (result) {
                                return <ViewerComputeResult data={result.data} />
                            }
                            if (cell.tagName !== 'SQLV2') {
                                return undefined
                            }
                            const selection = block.selection
                            const select = async (row: Record<string, unknown>): Promise<void> => {
                                if (!selection) {
                                    return
                                }
                                const sequence = ++selectionSequence.current
                                try {
                                    const input = await resolveAppSelection(selection, row, variables)
                                    if (!input || sequence !== selectionSequence.current || !logic.isMounted()) {
                                        return
                                    }
                                    changeInput(input.name, input.value)
                                    if (selection.tab_id && layout.tabs.some((tab) => tab.id === selection.tab_id)) {
                                        setActiveTab(selection.tab_id)
                                    }
                                    posthog.capture('notebook app result selected', {
                                        short_id: shortId,
                                        conditional: !!selection.condition,
                                    })
                                } catch (error) {
                                    if (isChunkLoadError(error)) {
                                        lemonToast.error('Reload the app to use this selection.', {
                                            button: { label: 'Reload', action: () => reloadAfterChunkLoadError(error) },
                                        })
                                        return
                                    }
                                    lemonToast.error(
                                        'Could not apply the selection. Check the Hog condition in the app builder.'
                                    )
                                }
                            }
                            return (
                                <PublishedNotebookQuery
                                    cell={cell}
                                    sessionId={sessionId}
                                    draft={!!viewer.draft}
                                    current={results?.outputs[cell.id]}
                                    pinned={publishedResults[cell.id]}
                                    chartInputFilters={chartInputFilters}
                                    selectionColumn={selection?.column}
                                    onSelectResultRow={selection ? select : undefined}
                                />
                            )
                        }}
                        onSource={(node) => router.actions.push(urls.notebook(shortId), {}, { node })}
                    />
                </WidgetFrameSessionContext.Provider>
            </NotebookAppQueryChoicesContext.Provider>
        </main>
    )
}
