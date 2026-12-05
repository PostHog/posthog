import { useActions, useValues } from 'kea'
import type { ComponentProps, ReactNode } from 'react'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { cn } from 'lib/utils/css-classes'
import { notebookNodeStalenessLogic } from 'scenes/notebooks/Notebook/notebookNodeStalenessLogic'

import { NotebookAppEditorAgentContext } from './NotebookAppAgentIntegration'
import { hiddenChoiceSources } from './notebookAppChoices'
import { NotebookAppChoiceSource } from './NotebookAppChoiceSource'
import { NotebookAppInspector } from './NotebookAppInspector'
import { notebookAppLogic } from './notebookAppLogic'
import { NotebookAppPalette } from './NotebookAppPalette'
import { NotebookAppTableCanvas } from './NotebookAppTableCanvas'
import { NotebookAppTemplateModal } from './NotebookAppTemplateModal'
import PublishedNotebookApp from './PublishedNotebookApp'

function DraftWorkspace({ visible, ...props }: ComponentProps<'fieldset'> & { visible: boolean }): JSX.Element | null {
    return visible ? <fieldset {...props} /> : null
}

/** The app builder's page skeleton: the view-specific header, notices, title and tabs go in the slots. */
export function NotebookAppBuilderPage({
    shortId,
    templateModalOpen,
    onTemplateModalOpenChange,
    header,
    notices,
    title,
    tabs,
}: {
    shortId: string
    templateModalOpen: boolean
    onTemplateModalOpenChange: (open: boolean) => void
    header: ReactNode
    notices: ReactNode
    title: ReactNode
    tabs: ReactNode
}): JSX.Element | null {
    const quillSurface = useQuillSurface()
    const { staleNodeIds } = useValues(notebookNodeStalenessLogic({ shortId }))
    const {
        layout,
        savedNotebook,
        savedNotebookLoading,
        markdownEditorValue,
        notebook,
        preview,
        activeTab,
        selectedBlock,
        selectedBlockId,
        cells,
        variables,
        canEdit,
        editing,
        emptyApp,
    } = useValues(notebookAppLogic({ shortId }))
    const {
        changeLayout,
        selectBlock,
        addBlock,
        addCell,
        updateBlock,
        removeBlock,
        duplicateBlock,
        moveBlock,
        moveBlockBy,
        useNotebookLayout,
        setInputValues,
        updateCellOutput,
        openSource,
    } = useActions(notebookAppLogic({ shortId }))
    if (!savedNotebook) {
        return null
    }
    const revision = notebook?.version ?? savedNotebook.version
    return (
        <div
            data-quill={quillSurface || undefined}
            className={cn('NotebookAppBuilder mt-4', quillSurface && 'flex flex-col gap-4')}
            data-attr="notebook-app-builder"
        >
            <NotebookAppEditorAgentContext shortId={shortId} />
            {editing && templateModalOpen && (
                <NotebookAppTemplateModal
                    shortId={shortId}
                    emptyApp={emptyApp}
                    onClose={() => onTemplateModalOpenChange(false)}
                />
            )}
            {canEdit &&
                hiddenChoiceSources(cells, layout.blocks, activeTab).map((cell) => (
                    <NotebookAppChoiceSource key={cell.id} shortId={shortId} cell={cell} />
                ))}
            {header}
            {notices}
            {preview && (
                <PublishedNotebookApp
                    key={JSON.stringify([revision, layout])}
                    shortId={shortId}
                    draft={{
                        revision: revision ?? 0,
                        title: savedNotebook.title || '',
                        markdown: markdownEditorValue,
                        variables,
                        layout,
                        published_at: null,
                        results_as_of: null,
                        has_previous: false,
                    }}
                />
            )}
            <DraftWorkspace visible={!preview} disabled={savedNotebookLoading} className="border-0 p-0 m-0 min-w-0">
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
                    <main
                        className={cn(
                            quillSurface ? 'flex min-w-0 flex-col gap-4' : 'min-w-0',
                            !layout.full_width && 'NotebookAppBuilder__page'
                        )}
                    >
                        {title}
                        {tabs}
                        <NotebookAppTableCanvas
                            layout={layout}
                            activeTab={activeTab}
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
                            onChooseTemplate={editing && emptyApp ? () => onTemplateModalOpenChange(true) : undefined}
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
