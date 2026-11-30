import './NotebookAppBuilder.scss'

import { useActions, useValues } from 'kea'
import { router } from 'kea-router'
import { useId, useMemo, useState } from 'react'

import { LemonBanner, LemonTabs, Spinner } from '@posthog/lemon-ui'

import { ApiConfig } from 'lib/api'
import { cn } from 'lib/utils/css-classes'
import { objectsEqual } from 'lib/utils/objects'
import { urls } from 'scenes/urls'

import type { NotebookAppReleaseApi } from '../generated/api.schemas'
import { WidgetFrameSessionContext } from '../NotebookNodeGeneratedWidget/widgetFrameSession'
import { appSourceCells } from './notebookAppLayout'
import { NotebookAppTableCanvas } from './NotebookAppTableCanvas'
import { notebookAppViewerLogic, type ViewerProps } from './notebookAppViewerLogic'
import { PublishedNotebookAppControls } from './PublishedNotebookAppControls'
import { PublishedNotebookQuery } from './PublishedNotebookQuery'
import { ViewerComputeCell } from './ViewerComputeCell'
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
    if (failed) {
        return (
            <LemonBanner type="warning" action={{ children: 'Retry', onClick: loadRelease }}>
                Could not open the app. Check that you have access and try again.
            </LemonBanner>
        )
    }
    return release ? (
        <AppSession key={release.revision} viewer={viewer} release={release} initialTab={initialTab} />
    ) : (
        <Spinner />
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
    const { variables, chartFilterVariables, results, nativeOutputIds, publishedResults, refreshFailed: error } = useValues(logic)
    const { changeInput, changeInputs } = useActions(logic)
    const cells = useMemo(() => appSourceCells(release.markdown), [release.markdown])
    const [activeTab, setActiveTab] = useState(
        layout.tabs.find((tab) => tab.id === initialTab)?.id ?? layout.tabs[0]?.id ?? ''
    )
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

    return (
        <main
            className={cn('NotebookAppBuilder mt-4', !layout.full_width && 'NotebookAppBuilder__page')}
            data-attr="notebook-app-builder"
        >
            <h1>{layout.title || release.title || 'Untitled app'}</h1>
            {layout.description && <p>{layout.description}</p>}
            <PublishedNotebookAppControls viewer={viewer} release={release} cells={cells} activeTab={activeTab} />
            {results?.variables.some(
                (variable) =>
                    !objectsEqual(variable.value, release.variables.find((v) => v.name === variable.name)?.value)
            ) &&
                layout.blocks.some(
                    (block) =>
                        block.kind === 'cell' &&
                        block.display !== 'source' &&
                        !results.outputs[block.node_id || ''] &&
                        !Object.values(results.outputs).some((output) =>
                            output.widgetSlots.some((slot) => slot.node_id === block.node_id)
                        )
                ) && (
                    <p className="text-secondary">
                        Filters update native SQL and its connected widgets. Run Python and connected queries to apply
                        your current inputs.
                    </p>
                )}
            {error && (
                <LemonBanner type="error" className="mb-3">
                    Could not update results. The last available results are still shown. Try again or reload the app
                    for the latest version.
                </LemonBanner>
            )}
            <LemonTabs
                activeKey={activeTab}
                onChange={setActiveTab}
                tabs={layout.tabs.map((tab) => ({ key: tab.id, label: tab.title }))}
            />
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
                    renderOutput={(cell, saved) => {
                        if (cell.type !== 'component') {
                            return
                        }
                        const sql = cell.tagName === 'SQLV2'
                        const savedOutput = sql ? (
                            <PublishedNotebookQuery
                                cell={cell}
                                sessionId={sessionId}
                                draft={!!viewer.draft}
                                current={results?.outputs[cell.id]}
                                pinned={publishedResults[cell.id]}
                                chartInputFilters={chartInputFilters}
                            />
                        ) : (
                            saved
                        )
                        if (
                            cell.tagName === 'PythonV2' ||
                            (sql &&
                                (cell.props.connectionId ||
                                    (nativeOutputIds !== null && !nativeOutputIds.includes(cell.id))))
                        ) {
                            return (
                                <ViewerComputeCell
                                    key={cell.id}
                                    viewer={viewer}
                                    cell={cell}
                                    variables={variables}
                                    saved={savedOutput}
                                />
                            )
                        }
                        return sql ? savedOutput : undefined
                    }}
                    onSource={(node) => router.actions.push(urls.notebook(shortId), {}, { node })}
                />
            </WidgetFrameSessionContext.Provider>
        </main>
    )
}
