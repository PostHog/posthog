import { useActions, useValues } from 'kea'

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

import { NotebookAppBuilderPage } from './NotebookAppBuilderPage'
import { notebookAppLogic } from './notebookAppLogic'
import { NotebookAppPublicationChecks } from './NotebookAppPublicationChecks'
import { QuillNotebookAppBuilderHeader } from './QuillNotebookAppBuilderHeader'
import { QuillNotebookAppBuilderNotices } from './QuillNotebookAppBuilderNotices'
import { QuillNotebookAppTabBar } from './QuillNotebookAppTabBar'

export function QuillNotebookAppBuilder({
    shortId,
    templateModalOpen,
    onTemplateModalOpenChange,
    onAskAi,
    onPublish,
    onRenameTab,
}: {
    shortId: string
    templateModalOpen: boolean
    onTemplateModalOpenChange: (open: boolean) => void
    onAskAi: () => void
    onPublish: () => void
    onRenameTab: (title: string) => void
}): JSX.Element {
    const {
        layout,
        notebook,
        savedNotebook,
        savedNotebookLoading,
        error,
        preview,
        activeTab,
        canEdit,
        editing,
        emptyApp,
        agentUpdatePending,
        builderChrome,
        sourceSavingReason,
        isRunning,
        progressLabel,
    } = useValues(notebookAppLogic({ shortId }))
    const {
        setPreview,
        saveApp,
        loadApp,
        undo,
        redo,
        selectBlock,
        unpublishApp,
        selectTab,
        addTab,
        removeTab,
        copyAppLink,
    } = useActions(notebookAppLogic({ shortId }))
    if (!savedNotebook && savedNotebookLoading) {
        return (
            <div data-quill className="flex flex-col gap-4 p-8" aria-busy aria-label="Loading app builder">
                <Skeleton className="h-6 w-48" />
                <Skeleton className="h-64 w-full" />
            </div>
        )
    }
    if (!savedNotebook) {
        return (
            <div data-quill>
                <Callout tone="destructive">
                    <CalloutContent>
                        <CalloutDescription>{error || 'Could not load the app builder. Try again.'}</CalloutDescription>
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
        <NotebookAppBuilderPage
            shortId={shortId}
            templateModalOpen={templateModalOpen}
            onTemplateModalOpenChange={onTemplateModalOpenChange}
            header={
                <QuillNotebookAppBuilderHeader
                    shortId={shortId}
                    chrome={builderChrome}
                    canEdit={canEdit}
                    editing={editing}
                    emptyApp={emptyApp}
                    preview={preview}
                    published={!!savedNotebook.app_published}
                    saving={savedNotebookLoading}
                    onAskAi={onAskAi}
                    onTogglePreview={() => setPreview(!preview)}
                    onSave={() => saveApp(false)}
                    onPublish={onPublish}
                    onAddFromTemplate={() => onTemplateModalOpenChange(true)}
                    onCopyAppLink={copyAppLink}
                    onUndo={undo}
                    onRedo={redo}
                    onAppSettings={() => selectBlock(null)}
                    onUnpublish={unpublishApp}
                />
            }
            notices={
                <>
                    <QuillNotebookAppBuilderNotices
                        error={error}
                        runningLabel={isRunning ? progressLabel || 'Updating notebook results…' : null}
                        agentUpdatePending={agentUpdatePending}
                        onLoadSavedDraft={loadApp}
                    />
                    {preview && (
                        <NotebookAppPublicationChecks shortId={shortId} sourceSavingReason={sourceSavingReason} />
                    )}
                </>
            }
            title={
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
            }
            tabs={
                <QuillNotebookAppTabBar
                    layout={layout}
                    selectedTab={activeTab}
                    editing={editing}
                    chrome={builderChrome}
                    onSelectTab={selectTab}
                    onAddTab={addTab}
                    onRemoveTab={() => removeTab(activeTab)}
                    onRenameTab={onRenameTab}
                />
            }
        />
    )
}
