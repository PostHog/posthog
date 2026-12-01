import './NotebookAppBuilder.scss'

import { useActions, useValues } from 'kea'
import { useMemo, useState } from 'react'

import { IconExpand } from '@posthog/icons'
import { LemonBanner, LemonButton, Spinner } from '@posthog/lemon-ui'

import { FloatingContainerContext } from 'lib/hooks/useFloatingContainerContext'
import { lemonToast } from 'lib/lemon-ui/LemonToast'

import type { NotebookAppBlockApi, NotebookAppReleaseApi } from '../generated/api.schemas'
import { WidgetFrameSessionContext } from '../NotebookNodeGeneratedWidget/widgetFrameSession'
import { NotebookAppBlock } from './NotebookAppBlock'
import { appSourceCells } from './notebookAppLayout'
import { notebookAppViewerLogic, type ViewerProps } from './notebookAppViewerLogic'
import { PublishedNotebookAppControls } from './PublishedNotebookAppControls'
import { viewerWidgetSession } from './viewerWidgetFrames'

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
    const { variables, results, dirty, auto, resultsLoading: busy, refreshFailed: failed } = useValues(logic)
    const { changeInput, changeInputs, refresh, setAuto } = useActions(logic)
    const cells = useMemo(() => appSourceCells(release.markdown), [release.markdown])
    const cell = cells.find(
        (item) => item.id === block.node_id && item.type === 'component' && item.tagName === 'Widget'
    )
    const [stage, setStage] = useState<HTMLElement | null>(null)
    const [legacyControls, setLegacyControls] = useState(false)
    const inputs = variables.map((variable) => {
        const input = release.layout.blocks.find((item) => item.kind === 'input' && item.variable === variable.name)
        return {
            ...variable,
            label: input?.title || variable.name,
            kind: input?.input_kind,
            options: input?.options,
            min: input?.min,
            max: input?.max,
            step: input?.step,
        }
    })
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
                {!cell ? (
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
                        <NotebookAppBlock
                            block={block}
                            cell={cell}
                            stale={false}
                            variables={variables}
                            canInteract={false}
                            onInput={changeInputs}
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
                            icon={<IconExpand />}
                            aria-label="Toggle full screen"
                            tooltip="Toggle full screen"
                            onClick={async () => {
                                try {
                                    if (document.fullscreenElement === stage) {
                                        await document.exitFullscreen()
                                    } else {
                                        await stage?.requestFullscreen()
                                    }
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
