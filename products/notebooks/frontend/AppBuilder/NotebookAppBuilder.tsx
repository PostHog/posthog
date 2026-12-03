import './NotebookAppBuilder.scss'

import { BindLogic, useActions, useValues } from 'kea'
import { type ComponentProps, useEffect, useState } from 'react'

import { IconPlus } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonDialog, LemonInput, LemonMenu, LemonTabs, Spinner } from '@posthog/lemon-ui'
import {
    Button,
    Callout,
    CalloutActions,
    CalloutContent,
    CalloutDescription,
    Heading,
    Skeleton,
    Text,
} from '@posthog/quill'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { cn } from 'lib/utils/css-classes'
import { notebookLogic } from 'scenes/notebooks/Notebook/notebookLogic'
import { notebookNodeStalenessLogic } from 'scenes/notebooks/Notebook/notebookNodeStalenessLogic'
import { NotebookRunAllButton } from 'scenes/notebooks/Notebook/NotebookRunAllButton'
import { notebookRunLogic } from 'scenes/notebooks/Notebook/notebookRunLogic'

import { aiShellLogic } from '~/layout/ai/aiShellLogic'
import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { SidePanelTab } from '~/types'

import { NotebookAppEditorAgentContext } from './NotebookAppAgentIntegration'
import { notebookAppBuilderChrome } from './notebookAppBuilderChrome'
import { hiddenChoiceSources } from './notebookAppChoices'
import { NotebookAppChoiceSource } from './NotebookAppChoiceSource'
import { NotebookAppInspector } from './NotebookAppInspector'
import { isEmptyAppLayout } from './notebookAppLayout'
import { notebookAppLogic } from './notebookAppLogic'
import { NotebookAppPalette } from './NotebookAppPalette'
import { NotebookAppPublicationChecks } from './NotebookAppPublicationChecks'
import { NotebookAppTableCanvas } from './NotebookAppTableCanvas'
import { NotebookAppTemplateModal } from './NotebookAppTemplateModal'
import PublishedNotebookApp from './PublishedNotebookApp'
import { QuillNotebookAppBuilderHeader } from './QuillNotebookAppBuilderHeader'
import { QuillNotebookAppBuilderNotices } from './QuillNotebookAppBuilderNotices'
import { QuillNotebookAppTabBar } from './QuillNotebookAppTabBar'

function DraftWorkspace({ visible, ...props }: ComponentProps<'fieldset'> & { visible: boolean }): JSX.Element | null {
    return visible ? <fieldset {...props} /> : null
}

export function NotebookAppBuilder({ shortId }: { shortId: string }): JSX.Element {
    const logic = notebookAppLogic({ shortId })
    const [templateModalOpen, setTemplateModalOpen] = useState(false)
    const { staleNodeIds } = useValues(notebookNodeStalenessLogic({ shortId }))
    const { isRunning, progressLabel } = useValues(notebookRunLogic({ shortId }))
    const { isPhaiSandboxFlagOn } = useValues(aiShellLogic)
    const { setPhaiViewMode } = useActions(aiShellLogic)
    const { openSidePanel } = useActions(sidePanelStateLogic)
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
    } = useValues(logic)
    const {
        changeLayout,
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
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    useEffect(() => {
        if (preview && !isRunning && !sourceSavingReason) {
            checkRelease(layout)
        }
    }, [checkRelease, preview, isRunning, sourceSavingReason, layout, savedNotebook?.version])
    const editing = !preview && canEditNotebook && !isTemplate
    const emptyApp = isEmptyAppLayout(layout)
    const selectedTab = layout.tabs.some((tab) => tab.id === activeTabId) ? activeTabId : (layout.tabs[0]?.id ?? '')
    if (!savedNotebook && savedNotebookLoading) {
        if (todayRailNav) {
            return (
                <div data-quill className="flex flex-col gap-4 p-8" aria-busy aria-label="Loading app builder">
                    <Skeleton className="h-6 w-48" />
                    <Skeleton className="h-64 w-full" />
                </div>
            )
        }
        return (
            <div className="p-8">
                <Spinner />
            </div>
        )
    }
    if (!savedNotebook) {
        if (todayRailNav) {
            return (
                <div data-quill>
                    <Callout tone="destructive">
                        <CalloutContent>
                            <CalloutDescription>
                                {error || 'Could not load the app builder. Try again.'}
                            </CalloutDescription>
                        </CalloutContent>
                        <CalloutActions>
                            <Button variant="outline" onClick={loadApp}>
                                Retry
                            </Button>
                        </CalloutActions>
                    </Callout>
                </div>
            )
        }
        return (
            <LemonBanner type="error" action={{ children: 'Retry', onClick: loadApp }}>
                {error || 'Could not load the app builder. Try again.'}
            </LemonBanner>
        )
    }
    const chrome = notebookAppBuilderChrome({
        shortId,
        savedNotebook,
        savedNotebookLoading,
        sourceSavingReason,
        isPhaiSandboxFlagOn,
        dirty,
        preview,
        isRunning,
        releaseReview,
        releaseReviewLoading,
        error,
        history,
        layout,
    })
    const canEdit = canEditNotebook && !isTemplate
    const askAi = (): void => {
        setPhaiViewMode('new')
        openSidePanel(SidePanelTab.Max)
    }
    const publish = (): void => (preview ? saveApp(true) : setPreview(true))
    const renameTab = (title: string): void =>
        changeLayout({
            ...layout,
            tabs: layout.tabs.map((tab) => (tab.id === selectedTab ? { ...tab, title } : tab)),
        })
    const previewApp = preview && (
        <PublishedNotebookApp
            key={JSON.stringify([notebook?.version ?? savedNotebook.version, layout])}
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
    )
    const palette = editing && (
        <NotebookAppPalette
            cells={cells}
            variables={variables}
            onAdd={addBlock}
            onAddCell={addCell}
            onUseNotebook={useNotebookLayout}
        />
    )
    const canvas = (
        <NotebookAppTableCanvas
            layout={layout}
            activeTab={selectedTab}
            cells={cells}
            staleNodeIds={staleNodeIds}
            variables={variables}
            editing={editing}
            selectedId={selectedBlockId}
            canInteract={canEdit}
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
    )
    const inspector = editing && (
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
    )
    const sharedTop = (
        <>
            <NotebookAppEditorAgentContext shortId={shortId} />
            {editing && templateModalOpen && (
                <NotebookAppTemplateModal
                    shortId={shortId}
                    emptyApp={emptyApp}
                    onClose={() => setTemplateModalOpen(false)}
                />
            )}
            {canEdit &&
                hiddenChoiceSources(cells, layout.blocks, selectedTab).map((cell) => (
                    <NotebookAppChoiceSource key={cell.id} shortId={shortId} cell={cell} />
                ))}
        </>
    )

    if (todayRailNav) {
        return (
            <div data-quill className="NotebookAppBuilder mt-4 flex flex-col gap-4" data-attr="notebook-app-builder">
                {sharedTop}
                <QuillNotebookAppBuilderHeader
                    shortId={shortId}
                    chrome={chrome}
                    canEdit={canEdit}
                    editing={editing}
                    emptyApp={emptyApp}
                    preview={preview}
                    published={!!savedNotebook.app_published}
                    saving={savedNotebookLoading}
                    onAskAi={askAi}
                    onTogglePreview={() => setPreview(!preview)}
                    onSave={() => saveApp(false)}
                    onPublish={publish}
                    onAddFromTemplate={() => setTemplateModalOpen(true)}
                    onUndo={undo}
                    onRedo={redo}
                    onAppSettings={() => selectBlock(null)}
                    onUnpublish={unpublishApp}
                />
                <QuillNotebookAppBuilderNotices
                    error={error}
                    runningLabel={isRunning ? progressLabel || 'Updating notebook results…' : null}
                    agentUpdatePending={agentUpdatePending}
                    onLoadSavedDraft={loadApp}
                />
                {preview && <NotebookAppPublicationChecks shortId={shortId} sourceSavingReason={sourceSavingReason} />}
                {previewApp}
                <DraftWorkspace visible={!preview} disabled={savedNotebookLoading} className="border-0 p-0 m-0 min-w-0">
                    <div className={editing ? 'NotebookAppBuilder__workspace' : ''}>
                        {palette}
                        <main
                            className={cn(
                                'flex min-w-0 flex-col gap-4',
                                !layout.full_width && 'NotebookAppBuilder__page'
                            )}
                        >
                            <div className="flex flex-col gap-1">
                                <Heading size="2xl" render={<h1 className="m-0" />}>
                                    {layout.title || notebook?.title || 'Untitled app'}
                                </Heading>
                                {layout.description && (
                                    <Text size="xs" variant="muted" render={<p className="m-0" />}>
                                        {layout.description}
                                    </Text>
                                )}
                            </div>
                            <QuillNotebookAppTabBar
                                layout={layout}
                                selectedTab={selectedTab}
                                editing={editing}
                                chrome={chrome}
                                onSelectTab={selectTab}
                                onAddTab={addTab}
                                onRemoveTab={() => removeTab(selectedTab)}
                                onRenameTab={renameTab}
                            />
                            {canvas}
                        </main>
                        {inspector}
                    </div>
                </DraftWorkspace>
            </div>
        )
    }

    return (
        <div className="NotebookAppBuilder mt-4" data-attr="notebook-app-builder">
            {sharedTop}
            <div className="flex flex-wrap items-center justify-between gap-2 mb-4">
                <div className="flex flex-wrap items-center gap-2">
                    <h2 className="m-0">App builder</h2>
                    <span className="text-secondary text-xs">{chrome.status}</span>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                    {canEdit && (
                        <>
                            <LemonButton
                                type="secondary"
                                size="small"
                                disabledReason={chrome.askAiDisabledReason}
                                onClick={askAi}
                                data-attr="notebook-app-ask-ai"
                            >
                                Ask AI
                            </LemonButton>
                            <LemonButton
                                type="secondary"
                                size="small"
                                disabledReason={chrome.previewDisabledReason}
                                onClick={() => setPreview(!preview)}
                                data-attr="notebook-app-preview"
                            >
                                {chrome.previewLabel}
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
                                disabledReason={chrome.saveDisabledReason}
                                data-attr="notebook-app-save"
                            >
                                Save draft
                            </LemonButton>
                            <LemonButton
                                type="primary"
                                size="small"
                                loading={savedNotebookLoading}
                                onClick={publish}
                                disabledReason={chrome.publishDisabledReason}
                                data-attr="notebook-app-publish"
                            >
                                {chrome.publishLabel}
                            </LemonButton>
                        </>
                    )}
                    <LemonMenu
                        items={[
                            { label: 'Open notebook', to: chrome.notebookUrl },
                            editing &&
                                !emptyApp && {
                                    label: 'Add from template…',
                                    'data-attr': 'notebook-app-add-from-template',
                                    disabledReason: chrome.templateDisabledReason,
                                    onClick: () => setTemplateModalOpen(true),
                                },
                            ...(savedNotebook.app_published
                                ? [{ label: 'View published app', to: chrome.appUrl }]
                                : []),
                            {
                                label: 'Copy app link',
                                disabledReason: chrome.copyLinkDisabledReason,
                                onClick: chrome.copyAppLink,
                            },
                            ...(canEdit
                                ? [
                                      {
                                          label: 'Edit history',
                                          items: [
                                              {
                                                  label: 'Undo',
                                                  disabledReason: chrome.undoDisabledReason,
                                                  onClick: undo,
                                              },
                                              {
                                                  label: 'Redo',
                                                  disabledReason: chrome.redoDisabledReason,
                                                  onClick: redo,
                                              },
                                          ],
                                      },
                                      { label: 'App settings', onClick: () => selectBlock(null) },
                                      {
                                          label: 'Unpublish',
                                          status: 'danger' as const,
                                          disabledReason: chrome.unpublishDisabledReason,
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
            {error && (
                <LemonBanner type="error" className="mb-4">
                    {error}
                </LemonBanner>
            )}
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
            {previewApp}
            <DraftWorkspace visible={!preview} disabled={savedNotebookLoading} className="border-0 p-0 m-0 min-w-0">
                <div className={editing ? 'NotebookAppBuilder__workspace' : ''}>
                    {palette}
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
                                            disabledReason: chrome.addTabDisabledReason,
                                            onClick: addTab,
                                        },
                                        {
                                            label: 'Remove tab',
                                            status: 'danger',
                                            disabledReason: chrome.removeTabDisabledReason,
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
                                onChange={renameTab}
                            />
                        )}
                        {canvas}
                    </main>
                    {inspector}
                </div>
            </DraftWorkspace>
        </div>
    )
}
