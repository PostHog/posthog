import { BindLogic, useValues } from 'kea'

import { Badge, Text } from '@posthog/quill'

import { TZLabel } from 'lib/components/TZLabel'
import { userLogic } from 'scenes/userLogic'

import { QuillNotebookChangesNotice } from 'products/notebooks/frontend/QuillNotebookChangesNotice'

import { getMarkdownNotebookMarkdown } from './Notebook/markdownNotebookV2'
import { notebookLogic } from './Notebook/notebookLogic'
import { QuillNotebookPresence } from './Notebook/QuillNotebookPresence'
import { QuillNotebookRunAllButton } from './Notebook/QuillNotebookRunAllButton'
import { QuillNotebookSyncStatus } from './Notebook/QuillNotebookSyncStatus'
import { QuillNotebookVariablesButton } from './Notebook/QuillNotebookVariablesButton'
import { NotebookTarget } from './types'

interface QuillNotebookSceneToolbarProps {
    shortId: string
    toolbarContainerRef: (element: HTMLDivElement | null) => void
}

export function QuillNotebookSceneToolbar({
    shortId,
    toolbarContainerRef,
}: QuillNotebookSceneToolbarProps): JSX.Element {
    const logicProps = { shortId, target: NotebookTarget.Scene }
    const { notebook, isLocalOnly } = useValues(notebookLogic(logicProps))
    const { user } = useValues(userLogic)
    const editor = notebook?.last_modified_by
    // Same wording as `ProfilePicture`, which names the LemonUI row's editor.
    const editorName = editor && (editor.email === user?.email ? 'you' : editor.first_name || editor.email)

    return (
        <div data-quill className="flex flex-wrap items-center gap-2">
            {notebook?.is_template && <Badge variant="info">Template</Badge>}
            {notebook?.last_modified_at && (
                <Text size="xs" variant="muted" className="m-0 flex items-center gap-1">
                    <span>Edited</span>
                    <TZLabel time={notebook.last_modified_at} />
                    {editorName && (
                        <>
                            <span>by</span>
                            <span className="ph-no-capture">{editorName}</span>
                        </>
                    )}
                </Text>
            )}
            <BindLogic logic={notebookLogic} props={logicProps}>
                <QuillNotebookVariablesButton />
                <QuillNotebookRunAllButton />
            </BindLogic>
            <div className="ms-auto flex min-w-0 flex-wrap items-center justify-end gap-2">
                <div ref={toolbarContainerRef} className="flex min-w-0 shrink empty:hidden" />
                <QuillNotebookSyncStatus {...logicProps} />
                {notebook && !notebook.is_template && !isLocalOnly && (
                    <QuillNotebookChangesNotice
                        notebookId={shortId}
                        markdown={getMarkdownNotebookMarkdown(notebook.content)}
                    />
                )}
                <QuillNotebookPresence {...logicProps} />
            </div>
        </div>
    )
}
