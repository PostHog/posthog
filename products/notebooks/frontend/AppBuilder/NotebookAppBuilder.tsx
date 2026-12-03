import './NotebookAppBuilder.scss'

import { BindLogic, useActions, useValues } from 'kea'
import { useEffect, useState } from 'react'

import { IconPlus } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonDialog, LemonInput, LemonMenu, LemonTabs, Spinner } from '@posthog/lemon-ui'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { notebookLogic } from 'scenes/notebooks/Notebook/notebookLogic'
import { NotebookRunAllButton } from 'scenes/notebooks/Notebook/NotebookRunAllButton'

import { aiShellLogic } from '~/layout/ai/aiShellLogic'
import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { SidePanelTab } from '~/types'

import { NotebookAppBuilderPage } from './NotebookAppBuilderPage'
import { notebookAppLogic } from './notebookAppLogic'
import { NotebookAppPublicationChecks } from './NotebookAppPublicationChecks'
import { QuillNotebookAppBuilder } from './QuillNotebookAppBuilder'

export function NotebookAppBuilder({ shortId }: { shortId: string }): JSX.Element {
    const logic = notebookAppLogic({ shortId })
    const [templateModalOpen, setTemplateModalOpen] = useState(false)
    const { setPhaiViewMode } = useActions(aiShellLogic)
    const { openSidePanel } = useActions(sidePanelStateLogic)
    const {
        layout,
        savedNotebook,
        savedNotebookLoading,
        error,
        preview,
        activeTab,
        notebook,
        agentUpdatePending,
        canEdit,
        editing,
        emptyApp,
        builderChrome: chrome,
        sourceSavingReason,
        isRunning,
        progressLabel,
    } = useValues(logic)
    const { changeLayout, selectBlock, selectTab, setPreview, addTab, removeTab, undo, redo } = useActions(logic)
    const { saveApp, loadApp, unpublishApp, checkRelease, copyAppLink } = useActions(logic)
    const quillSurface = useQuillSurface()
    useEffect(() => {
        if (preview && !isRunning && !sourceSavingReason) {
            checkRelease(layout)
        }
    }, [checkRelease, preview, isRunning, sourceSavingReason, layout, savedNotebook?.version])
    const askAi = (): void => {
        setPhaiViewMode('new')
        openSidePanel(SidePanelTab.Max)
    }
    const publish = (): void => (preview ? saveApp(true) : setPreview(true))
    const renameTab = (title: string): void =>
        changeLayout({
            ...layout,
            tabs: layout.tabs.map((tab) => (tab.id === activeTab ? { ...tab, title } : tab)),
        })
    if (quillSurface) {
        return (
            <QuillNotebookAppBuilder
                shortId={shortId}
                templateModalOpen={templateModalOpen}
                onTemplateModalOpenChange={setTemplateModalOpen}
                onAskAi={askAi}
                onPublish={publish}
                onRenameTab={renameTab}
            />
        )
    }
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
    return (
        <NotebookAppBuilderPage
            shortId={shortId}
            templateModalOpen={templateModalOpen}
            onTemplateModalOpenChange={setTemplateModalOpen}
            header={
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
                                    onClick: copyAppLink,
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
            }
            notices={
                <>
                    {error && (
                        <LemonBanner type="error" className="mb-4">
                            {error}
                        </LemonBanner>
                    )}
                    {preview && (
                        <NotebookAppPublicationChecks shortId={shortId} sourceSavingReason={sourceSavingReason} />
                    )}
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
                </>
            }
            title={
                <div className="mb-4">
                    <h1 className="mb-2">{layout.title || notebook?.title || 'Untitled app'}</h1>
                    {layout.description && <p className="text-secondary">{layout.description}</p>}
                </div>
            }
            tabs={
                <>
                    <div className="flex flex-wrap items-center gap-2 mb-4">
                        <LemonTabs
                            activeKey={activeTab}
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
                                        onClick: () => removeTab(activeTab),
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
                            value={layout.tabs.find((tab) => tab.id === activeTab)?.title ?? ''}
                            maxLength={80}
                            onChange={renameTab}
                        />
                    )}
                </>
            }
        />
    )
}
