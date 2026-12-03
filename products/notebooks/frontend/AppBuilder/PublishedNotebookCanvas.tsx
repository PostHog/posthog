import './NotebookAppBuilder.scss'

import { useActions, useValues } from 'kea'
import posthog from 'posthog-js'
import { useContext, useMemo, useState } from 'react'

import { LemonBanner, LemonButton, Spinner } from '@posthog/lemon-ui'

import { FloatingContainerContext } from 'lib/hooks/useFloatingContainerContext'
import { IconFullScreen } from 'lib/lemon-ui/icons'
import { lemonToast } from 'lib/lemon-ui/LemonToast'

import type { NotebookAppBlockApi, NotebookAppReleaseApi } from '../generated/api.schemas'
import { WidgetFrameSessionContext } from '../NotebookNodeGeneratedWidget/widgetFrameSession'
import { appSourceCells } from './notebookAppLayout'
import { notebookAppViewerLogic, type ViewerProps } from './notebookAppViewerLogic'
import { NotebookAppWidget } from './NotebookAppWidget'
import { NotebookChartAppearanceContext } from './notebookChartAppearance'
import { PublishedNotebookAppControls } from './PublishedNotebookAppControls'
import { viewerCanvasInputs, viewerWidgetSession } from './viewerWidgetFrames'

export function PublishedNotebookCanvas({
    viewer,
    release,
    block,
}: {
    viewer: ViewerProps
    release: NotebookAppReleaseApi
    block: NotebookAppBlockApi
}): JSX.Element {
    const logic = notebookAppViewerLogic(viewer)
    const appearance = useContext(NotebookChartAppearanceContext)
    const {
        variables,
        results,
        publishedResults,
        dirty,
        auto,
        resultsLoading: busy,
        refreshFailed: failed,
    } = useValues(logic)
    const { changeInput, refresh, setAuto } = useActions(logic)
    const cells = useMemo(() => appSourceCells(release.markdown), [release.markdown])
    const cell = cells.find(
        (item) => item.id === block.node_id && item.type === 'component' && item.tagName === 'Widget'
    )
    const [stage, setStage] = useState<HTMLElement | null>(null)
    const [legacyControls, setLegacyControls] = useState(false)
    const inputs = useMemo(
        () => viewerCanvasInputs(variables, release, results?.outputs ?? {}, publishedResults),
        [variables, release, results, publishedResults]
    )
    const controls = { viewer, release, cells, activeTab: release.layout.tabs[0]?.id ?? '' }
    const waitingForFrames = !!block.canvas_exports?.length && !results

    return (
        <FloatingContainerContext.Provider value={stage}>
            <main
                ref={setStage}
                className="NotebookAppBuilder NotebookAppBuilder__canvas"
                aria-label={release.layout.title || release.title || 'Notebook app'}
                data-attr="notebook-app-builder"
                data-legacy-controls={legacyControls || undefined}
            >
                {appearance?.editor}
                {!cell && block.kind !== 'widget' ? (
                    <LemonBanner type="warning">Choose a generated React widget for this canvas.</LemonBanner>
                ) : waitingForFrames ? (
                    <div className="NotebookAppBuilder__canvas-loading" role="status">
                        {failed ? (
                            <LemonBanner type="error" action={{ children: 'Retry', onClick: () => refresh() }}>
                                Couldn't load app data.
                            </LemonBanner>
                        ) : (
                            <>
                                <Spinner /> Loading app data…
                            </>
                        )}
                    </div>
                ) : (
                    <WidgetFrameSessionContext.Provider
                        value={(nodeId, versionId) => ({
                            ...viewerWidgetSession(results?.outputs ?? {}, nodeId, versionId, block.canvas_exports, {
                                inputs,
                                chartSettings: appearance?.settings ?? release.layout.chart_settings,
                                changeChart: appearance?.change,
                                changeInput,
                                refreshState: { auto, busy, dirty, failed },
                                apply: () => {
                                    if (!logic.values.resultsLoading) {
                                        refresh(!logic.values.dirty)
                                    }
                                },
                                setAuto,
                                setLegacyControls,
                            }),
                            refreshVersionBindings: refresh,
                        })}
                    >
                        <NotebookAppWidget
                            project={viewer.project}
                            shortId={viewer.shortId}
                            nodeId={block.node_id!}
                            versionId={viewer.draft ? undefined : block.widget_version_id}
                        />
                    </WidgetFrameSessionContext.Provider>
                )}
                {legacyControls && (
                    <div className="NotebookAppBuilder__canvas-legacy bg-primary p-2 border rounded">
                        {failed && (
                            <LemonBanner type="error">Couldn't update app data. Try refreshing again.</LemonBanner>
                        )}
                        <PublishedNotebookAppControls {...controls} mode="refresh" />
                    </div>
                )}
                <div className="NotebookAppBuilder__canvas-tools">
                    {document.fullscreenEnabled && (
                        <LemonButton
                            size="xsmall"
                            icon={<IconFullScreen />}
                            data-attr="notebook-app-fullscreen"
                            aria-label="Toggle full screen"
                            tooltip="Toggle full screen"
                            onClick={async () => {
                                try {
                                    if (document.fullscreenElement === stage) {
                                        await document.exitFullscreen()
                                    } else {
                                        await stage?.requestFullscreen()
                                    }
                                    posthog.capture('notebook app fullscreen toggled', {
                                        short_id: viewer.shortId,
                                        fullscreen: document.fullscreenElement === stage,
                                    })
                                } catch {
                                    lemonToast.error("Couldn't change full screen mode.")
                                }
                            }}
                        />
                    )}
                    {!viewer.draft && (
                        <details>
                            <summary>App menu</summary>
                            <div className="NotebookAppBuilder__canvas-menu bg-primary border rounded p-3">
                                <PublishedNotebookAppControls {...controls} mode="navigation" />
                            </div>
                        </details>
                    )}
                </div>
            </main>
        </FloatingContainerContext.Provider>
    )
}
