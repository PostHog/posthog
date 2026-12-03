import './NotebookAppBuilder.scss'

import { BindLogic, useActions, useValues } from 'kea'
import { router } from 'kea-router'
import posthog from 'posthog-js'
import { type ComponentProps, useEffect, useState } from 'react'

import { IconPlus } from '@posthog/icons'
import {
    LemonBanner,
    LemonButton,
    LemonDialog,
    LemonInput,
    LemonMenu,
    LemonModal,
    LemonSegmentedButton,
    LemonTabs,
    Spinner,
} from '@posthog/lemon-ui'

import { copyToClipboard } from 'lib/utils/copyToClipboard'
import { cn } from 'lib/utils/css-classes'
import { notebookLogic } from 'scenes/notebooks/Notebook/notebookLogic'
import { notebookNodeStalenessLogic } from 'scenes/notebooks/Notebook/notebookNodeStalenessLogic'
import { NotebookRunAllButton } from 'scenes/notebooks/Notebook/NotebookRunAllButton'
import { notebookRunLogic } from 'scenes/notebooks/Notebook/notebookRunLogic'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { aiShellLogic } from '~/layout/ai/aiShellLogic'

import { improveNotebookCanvas } from './improveNotebookCanvas'
import { NotebookAppEditorAgentContext } from './NotebookAppAgentIntegration'
import { hiddenResultSources } from './notebookAppChoices'
import { NotebookAppInspector } from './NotebookAppInspector'
import { appLayoutForPresentation, isEmptyAppLayout } from './notebookAppLayout'
import { notebookAppLogic } from './notebookAppLogic'
import { NotebookAppPalette } from './NotebookAppPalette'
import { NotebookAppPublicationChecks } from './NotebookAppPublicationChecks'
import { NotebookAppSettings } from './NotebookAppSettings'
import { NotebookAppSourceResult } from './NotebookAppSourceResult'
import { NotebookAppTableCanvas } from './NotebookAppTableCanvas'
import { NotebookAppTemplateModal } from './NotebookAppTemplateModal'
import { NotebookCanvasPrompt } from './NotebookCanvasPrompt'
import { NotebookCanvasSettings } from './NotebookCanvasSettings'
import { NotebookChartAppearanceContext } from './notebookChartAppearance'
import { NotebookChartAppearanceEditor } from './NotebookChartAppearanceEditor'
import PublishedNotebookApp from './PublishedNotebookApp'

function DraftWorkspace({ visible, ...props }: ComponentProps<'fieldset'> & { visible: boolean }): JSX.Element | null {
    return visible ? <fieldset {...props} /> : null
}

export function NotebookAppBuilder({ shortId }: { shortId: string }): JSX.Element {
    const logic = notebookAppLogic({ shortId })
    const [templateModalOpen, setTemplateModalOpen] = useState(false)
    const [settingsOpen, setSettingsOpen] = useState(false)
    const { searchParams } = useValues(router)
    const choosingInitialTemplate = searchParams.template === 'choose'
    const closeTemplateModal = (): void => {
        setTemplateModalOpen(false)
        if (choosingInitialTemplate) {
            const { template: _, ...params } = searchParams
            router.actions.replace(urls.notebook(shortId), params)
        }
    }
    const { staleNodeIds } = useValues(notebookNodeStalenessLogic({ shortId }))
    const { isRunning, progressLabel } = useValues(notebookRunLogic({ shortId }))
    const { isPhaiSandboxFlagOn } = useValues(aiShellLogic)
    const { currentTeamId } = useValues(teamLogic)
    const { setPhaiViewMode } = useActions(aiShellLogic)
    const { notebookLoading, localContent } = useValues(notebookLogic({ shortId }))
    const sourceSavingReason =
        notebookLoading || localContent !== null ? 'Wait for the notebook to finish saving.' : undefined
    const {
        layout,
        savedNotebook,
        markdownEditorValue,
        savedNotebookLoading,
        error,
        preview,
        releaseReview,
        releaseReviewLoading,
        activeTabId,
        selectedBlock,
        selectedBlockId,
        cells,
        variables,
        canEditNotebook,
        isTemplate,
        dirty,
        history,
        notebook,
        agentUpdatePending,
        editingChartAppearance,
    } = useValues(logic)
    const {
        changeLayout,
        updateChartAppearance,
        editChartAppearance,
        selectBlock,
        selectTab,
        setPreview,
        addBlock,
        addCell,
        updateBlock,
        removeBlock,
        duplicateBlock,
        moveBlock,
        moveBlockBy,
        addTab,
        removeTab,
        useNotebookLayout,
        undo,
        redo,
        setInputValues,
        updateCellOutput,
        openSource,
        saveApp,
        loadApp,
        unpublishApp,
        checkRelease,
    } = useActions(logic)
    useEffect(() => {
        if (preview && !isRunning && !sourceSavingReason) {
            checkRelease(layout)
        }
    }, [checkRelease, preview, isRunning, sourceSavingReason, layout, savedNotebook?.version])
    const editable = canEditNotebook && !isTemplate
    const editing = !preview && editable
    const emptyApp = isEmptyAppLayout(layout)
    const canvas = layout.blocks.find((block) => block.canvas_exports !== undefined)
    const canvasPresentation = !!canvas || layout.presentation === 'canvas'
    const canvasNeedsSave =
        canvas?.kind === 'widget' &&
        ![savedNotebook?.app_draft, savedNotebook?.app_published].some((savedLayout) =>
            savedLayout?.blocks.some((block) => block.node_id === canvas.node_id)
        )
    const previewDisabledReason =
        sourceSavingReason || (canvasNeedsSave ? 'Save the draft before previewing this canvas.' : undefined)
    const changePresentation = (presentation: 'canvas' | 'grid'): void => {
        if (presentation === (canvasPresentation ? 'canvas' : 'grid')) {
            return
        }
        const apply = (): void => {
            changeLayout(appLayoutForPresentation(layout, presentation))
            posthog.capture('notebook app presentation changed', { short_id: shortId, presentation })
        }
        if (layout.blocks.some((block) => block.kind !== 'input') || layout.tabs.length > 1) {
            LemonDialog.open({
                title: presentation === 'canvas' ? 'Switch to an interactive canvas?' : 'Switch to a notebook grid?',
                description:
                    presentation === 'canvas'
                        ? 'This replaces the draft grid with a blank canvas. Your notebook content and input controls stay intact. Use Edit history → Undo to restore the grid.'
                        : 'This replaces the draft canvas with a grid for notebook cells. Your notebook content and input controls stay intact. Use Edit history → Undo to restore the canvas.',
                primaryButton: {
                    children: presentation === 'canvas' ? 'Switch to canvas' : 'Switch to grid',
                    onClick: apply,
                },
                secondaryButton: { children: 'Cancel' },
            })
        } else {
            apply()
        }
    }
    const emptyCanvas = canvasPresentation && !canvas
    const showViewer = !emptyCanvas && !canvasNeedsSave && (preview || !!canvas)
    const selectedTab = layout.tabs.some((tab) => tab.id === activeTabId) ? activeTabId : (layout.tabs[0]?.id ?? '')
    if (!savedNotebook && savedNotebookLoading) {
        return (
            <div className="p-8">
                <Spinner />
            </div>
        )
    }
    if (!savedNotebook) {
        return (
            <LemonBanner type="error" action={{ children: 'Retry', onClick: loadApp }}>
                {error || 'Could not load the app builder. Try again.'}
            </LemonBanner>
        )
    }
    const prompt = editable && (
        <NotebookCanvasPrompt
            key={JSON.stringify([shortId, canvas?.node_id])}
            requestRevision={JSON.stringify([savedNotebook.app_revision, savedNotebook.version])}
            hasApp={!canvasPresentation}
            widget={
                canvas?.node_id && currentTeamId && !canvasNeedsSave
                    ? { project: String(currentTeamId), shortId, nodeId: canvas.node_id }
                    : undefined
            }
            improveWidget={
                canvas && currentTeamId
                    ? (prompt, generationId) =>
                          improveNotebookCanvas(
                              currentTeamId,
                              shortId,
                              canvas,
                              markdownEditorValue,
                              prompt,
                              generationId
                          )
                    : undefined
            }
            agentDisabledReason={!isPhaiSandboxFlagOn ? 'Notebook edits require access to PostHog AI 2.0.' : undefined}
            openAgent={() => setPhaiViewMode('new')}
            disabledReason={
                sourceSavingReason ||
                (dirty || savedNotebookLoading ? 'Save the draft before sending a request.' : undefined)
            }
        />
    )
    return (
        <div className="NotebookAppBuilder mt-4" data-attr="notebook-app-builder">
            <NotebookAppEditorAgentContext shortId={shortId} canvasNodeId={canvas?.node_id} />
            {editing && (templateModalOpen || choosingInitialTemplate) && (
                <NotebookAppTemplateModal
                    shortId={shortId}
                    cells={cells}
                    saving={savedNotebookLoading}
                    onBlankSlate={closeTemplateModal}
                    onSubmit={async (sources) => {
                        await logic.asyncActions.createLaunchReview(sources)
                        return logic.values.error
                    }}
                    emptyApp={emptyApp || choosingInitialTemplate}
                    showBlankSlate={choosingInitialTemplate}
                    onClose={closeTemplateModal}
                />
            )}
            {editable && settingsOpen && (
                <LemonModal title="App settings" onClose={() => setSettingsOpen(false)} width={640}>
                    <div className="flex flex-col gap-3">
                        <NotebookAppSettings layout={layout} onChange={changeLayout} />
                        {!canvasNeedsSave && (
                            <NotebookCanvasSettings
                                layout={layout}
                                markdown={markdownEditorValue}
                                cells={cells}
                                variables={variables}
                                onChange={changeLayout}
                                onSource={openSource}
                            />
                        )}
                    </div>
                    <LemonModal.Footer>
                        <LemonButton type="primary" onClick={() => setSettingsOpen(false)}>
                            Done
                        </LemonButton>
                    </LemonModal.Footer>
                </LemonModal>
            )}
            {canEditNotebook &&
                !isTemplate &&
                hiddenResultSources(cells, layout.blocks, selectedTab).map((cell) => (
                    <NotebookAppSourceResult key={cell.id} shortId={shortId} cell={cell} />
                ))}
            <div className="flex flex-wrap items-center justify-between gap-2 mb-4">
                <div className="flex flex-wrap items-center gap-2">
                    <h2 className="m-0">App builder</h2>
                    <span className="text-secondary text-xs">
                        {dirty ? 'Unsaved changes' : savedNotebook.app_draft ? 'Draft saved' : 'New app'}
                    </span>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                    {editable && (
                        <>
                            <LemonButton
                                type="secondary"
                                size="small"
                                disabledReason={preview ? undefined : previewDisabledReason}
                                onClick={() => setPreview(!preview)}
                                data-attr="notebook-app-preview"
                            >
                                {preview ? 'Back to builder' : 'Preview'}
                            </LemonButton>
                            {preview && (
                                <BindLogic logic={notebookLogic} props={{ shortId }}>
                                    <NotebookRunAllButton type="secondary" size="small" />
                                </BindLogic>
                            )}
                            <LemonButton
                                type="secondary"
                                size="small"
                                loading={savedNotebookLoading}
                                onClick={() => saveApp(false)}
                                disabledReason={sourceSavingReason || (!dirty ? 'No unsaved changes' : undefined)}
                                data-attr="notebook-app-save"
                            >
                                Save draft
                            </LemonButton>
                            <LemonButton
                                type="primary"
                                size="small"
                                loading={savedNotebookLoading}
                                onClick={() => (preview ? saveApp(true) : setPreview(true))}
                                disabledReason={
                                    previewDisabledReason ||
                                    (preview &&
                                    (isRunning ||
                                        releaseReviewLoading ||
                                        !releaseReview ||
                                        error ||
                                        releaseReview.problems.length)
                                        ? 'Check the preview before publishing.'
                                        : undefined)
                                }
                                data-attr="notebook-app-publish"
                            >
                                {preview ? 'Publish release' : 'Review and publish'}
                            </LemonButton>
                        </>
                    )}
                    <LemonMenu
                        items={[
                            { label: 'Open notebook', to: urls.notebook(shortId) },
                            editing &&
                                !canvasPresentation &&
                                !emptyApp && {
                                    label: 'Add from template…',
                                    'data-attr': 'notebook-app-add-from-template',
                                    disabledReason: savedNotebookLoading
                                        ? 'Wait for the draft to finish saving.'
                                        : undefined,
                                    onClick: () => setTemplateModalOpen(true),
                                },
                            ...(savedNotebook.app_published
                                ? [{ label: 'View published app', to: `${urls.notebook(shortId)}?view=app` }]
                                : []),
                            {
                                label: 'Copy app link',
                                disabledReason: !savedNotebook.app_published ? 'Publish a layout first' : undefined,
                                onClick: () =>
                                    void copyToClipboard(
                                        `${window.location.origin}${urls.notebook(shortId)}?view=app`,
                                        'App link'
                                    ),
                            },
                            ...(editable
                                ? [
                                      {
                                          label: 'Edit history',
                                          items: [
                                              {
                                                  label: 'Undo',
                                                  disabledReason:
                                                      !history.past.length || savedNotebookLoading
                                                          ? 'Nothing to undo'
                                                          : undefined,
                                                  onClick: undo,
                                              },
                                              {
                                                  label: 'Redo',
                                                  disabledReason:
                                                      !history.future.length || savedNotebookLoading
                                                          ? 'Nothing to redo'
                                                          : undefined,
                                                  onClick: redo,
                                              },
                                          ],
                                      },
                                      {
                                          label: 'App settings',
                                          'data-attr': 'notebook-app-settings',
                                          onClick: () => {
                                              setSettingsOpen(true)
                                              posthog.capture('notebook app settings opened', { short_id: shortId })
                                          },
                                      },
                                      {
                                          label: 'Unpublish',
                                          status: 'danger' as const,
                                          disabledReason:
                                              !savedNotebook.app_published || savedNotebookLoading
                                                  ? 'No published app'
                                                  : undefined,
                                          onClick: unpublishApp,
                                      },
                                  ]
                                : []),
                        ]}
                    >
                        <LemonButton size="small" aria-label="More app actions">
                            •••
                        </LemonButton>
                    </LemonMenu>
                </div>
            </div>
            {editing && (
                <div className="mb-4" role="group" aria-label="App type">
                    <div className="flex flex-wrap items-center gap-2">
                        <span className="font-semibold">App type</span>
                        <LemonSegmentedButton
                            size="small"
                            value={canvasPresentation ? 'canvas' : 'grid'}
                            onChange={changePresentation}
                            disabledReason={
                                sourceSavingReason ||
                                (savedNotebookLoading ? 'Wait for the draft to finish saving.' : undefined)
                            }
                            options={[
                                {
                                    value: 'canvas',
                                    label: 'Interactive canvas',
                                    'data-attr': 'notebook-app-switch-to-canvas',
                                },
                                {
                                    value: 'grid',
                                    label: 'Notebook grid',
                                    'data-attr': 'notebook-app-switch-to-grid',
                                },
                            ]}
                        />
                    </div>
                    <p className="text-secondary text-sm mt-2 mb-0">
                        {canvasPresentation
                            ? 'Describe an interactive app to build on a full-page canvas.'
                            : 'Arrange notebook cells into a grid of cards and tabs.'}
                    </p>
                </div>
            )}
            {error && (
                <LemonBanner type="error" className="mb-4">
                    {error}
                </LemonBanner>
            )}
            {emptyCanvas && (
                <main aria-label="App canvas preview" className="NotebookAppBuilder__canvas-start">
                    <div className="w-full max-w-160">
                        <h2>{layout.title || savedNotebook.title || 'New app'}</h2>
                        {prompt}
                    </div>
                </main>
            )}
            {!emptyCanvas && prompt}
            {preview && <NotebookAppPublicationChecks shortId={shortId} sourceSavingReason={sourceSavingReason} />}
            {isRunning && (
                <LemonBanner type="info" className="mb-4">
                    {progressLabel || 'Updating notebook results…'}
                </LemonBanner>
            )}
            {agentUpdatePending && (
                <LemonBanner
                    type="info"
                    className="mb-4"
                    action={{
                        children: 'Load saved draft',
                        onClick: () =>
                            LemonDialog.open({
                                title: 'Load the saved app?',
                                description: 'This replaces your unsaved layout changes with the saved app.',
                                primaryButton: { children: 'Load saved draft', onClick: loadApp },
                                secondaryButton: { children: 'Keep editing' },
                            }),
                    }}
                >
                    AI updated this app. Your local changes have been kept.
                </LemonBanner>
            )}
            {canvasNeedsSave && (
                <div
                    className="NotebookAppBuilder__canvas-loading border rounded p-12 text-secondary text-center"
                    role="status"
                >
                    Save the draft to start building your canvas.
                </div>
            )}
            {showViewer && (
                <NotebookChartAppearanceContext.Provider
                    value={{
                        settings: layout.chart_settings ?? [],
                        change: canEditNotebook && !preview && !savedNotebookLoading ? editChartAppearance : undefined,
                        editor: editing && !savedNotebookLoading && editingChartAppearance && (
                            <NotebookChartAppearanceEditor
                                key={editingChartAppearance.id}
                                setting={editingChartAppearance}
                                overrides={layout.chart_settings?.find(({ id }) => id === editingChartAppearance.id)}
                                onSave={updateChartAppearance}
                                onClose={() => editChartAppearance(null)}
                            />
                        ),
                    }}
                >
                    <PublishedNotebookApp
                        key={JSON.stringify([
                            notebook?.version ?? savedNotebook.version,
                            { ...layout, chart_settings: undefined },
                        ])}
                        shortId={shortId}
                        draft={{
                            revision: notebook?.version ?? savedNotebook.version ?? 0,
                            title: savedNotebook.title || '',
                            markdown: markdownEditorValue,
                            variables,
                            layout,
                            published_at: null,
                            results_as_of: null,
                            has_previous: false,
                        }}
                    />
                </NotebookChartAppearanceContext.Provider>
            )}
            <DraftWorkspace
                visible={!showViewer && !emptyCanvas && !canvasNeedsSave}
                disabled={savedNotebookLoading}
                className="border-0 p-0 m-0 min-w-0"
            >
                <div className={editing ? 'NotebookAppBuilder__workspace' : ''}>
                    {editing && (
                        <NotebookAppPalette
                            cells={cells}
                            variables={variables}
                            onAdd={addBlock}
                            onAddCell={addCell}
                            onUseNotebook={useNotebookLayout}
                        />
                    )}
                    <main className={cn('min-w-0', !layout.full_width && 'NotebookAppBuilder__page')}>
                        <div className="mb-4">
                            <h1 className="mb-2">{layout.title || notebook?.title || 'Untitled app'}</h1>
                            {layout.description && <p className="text-secondary">{layout.description}</p>}
                        </div>
                        <div className="flex flex-wrap items-center gap-2 mb-4">
                            <LemonTabs
                                activeKey={selectedTab}
                                onChange={selectTab}
                                tabs={layout.tabs.map((tab) => ({ key: tab.id, label: tab.title }))}
                            />
                            {editing && (
                                <LemonMenu
                                    items={[
                                        {
                                            label: 'Add tab',
                                            icon: <IconPlus />,
                                            disabledReason: layout.tabs.length >= 20 ? 'Maximum 20 tabs' : undefined,
                                            onClick: addTab,
                                        },
                                        {
                                            label: 'Remove tab',
                                            status: 'danger',
                                            disabledReason:
                                                layout.tabs.length <= 1 ? 'Keep at least one tab' : undefined,
                                            onClick: () => removeTab(selectedTab),
                                        },
                                    ]}
                                >
                                    <LemonButton size="xsmall" aria-label="Tab actions">
                                        •••
                                    </LemonButton>
                                </LemonMenu>
                            )}
                        </div>
                        {editing && (
                            <LemonInput
                                className="mb-4"
                                size="small"
                                aria-label="Tab name"
                                value={layout.tabs.find((tab) => tab.id === selectedTab)?.title ?? ''}
                                maxLength={80}
                                onChange={(title) =>
                                    changeLayout({
                                        ...layout,
                                        tabs: layout.tabs.map((tab) =>
                                            tab.id === selectedTab ? { ...tab, title } : tab
                                        ),
                                    })
                                }
                            />
                        )}
                        <NotebookAppTableCanvas
                            layout={layout}
                            activeTab={selectedTab}
                            cells={cells}
                            staleNodeIds={staleNodeIds}
                            variables={variables}
                            editing={editing}
                            selectedId={selectedBlockId}
                            canInteract={editable}
                            onSelect={selectBlock}
                            onResize={updateBlock}
                            onMove={moveBlock}
                            onMoveBy={moveBlockBy}
                            onDuplicate={duplicateBlock}
                            onRemove={removeBlock}
                            onSource={openSource}
                            onChooseTemplate={editing && emptyApp ? () => setTemplateModalOpen(true) : undefined}
                            onInput={setInputValues}
                            onCellOutput={updateCellOutput}
                        />
                    </main>
                    {editing && (
                        <NotebookAppInspector
                            layout={layout}
                            block={selectedBlock}
                            cells={cells}
                            variables={variables}
                            onLayout={changeLayout}
                            onBlock={updateBlock}
                            onClose={() => selectBlock(null)}
                            onSource={openSource}
                        />
                    )}
                </div>
            </DraftWorkspace>
        </div>
    )
}
