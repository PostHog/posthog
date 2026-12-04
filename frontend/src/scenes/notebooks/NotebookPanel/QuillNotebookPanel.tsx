import './QuillNotebookPanel.scss'

import { useValues } from 'kea'

import { QuillNotebookChangesNotice } from 'products/notebooks/frontend/QuillNotebookChangesNotice'

import { getMarkdownNotebookMarkdown } from '../Notebook/markdownNotebookV2'
import { Notebook } from '../Notebook/Notebook'
import { notebookLogic } from '../Notebook/notebookLogic'
import { QuillNotebookPresence } from '../Notebook/QuillNotebookPresence'
import { QuillNotebookSyncStatus } from '../Notebook/QuillNotebookSyncStatus'
import { NotebookTarget } from '../types'
import { notebookPanelLogic } from './notebookPanelLogic'

/**
 * Unlike the LemonUI `NotebookPanel`, it has no drop zone: under the Today layout the tab never opens on its own when
 * something is dragged. It opens from entry points that name a notebook, such as an account's notes.
 */
export function QuillNotebookPanel(): JSX.Element {
    const { selectedNotebook } = useValues(notebookPanelLogic)
    const { notebook, isLocalOnly } = useValues(
        notebookLogic({ shortId: selectedNotebook, target: NotebookTarget.Popover })
    )

    return (
        <div data-quill className="QuillNotebookPanel flex min-h-0 flex-1 flex-col">
            <div className="flex min-h-9 shrink-0 flex-wrap items-center gap-2 border-b border-border px-3 py-1">
                <QuillNotebookSyncStatus shortId={selectedNotebook} />
                {notebook && !notebook.is_template && !isLocalOnly && (
                    <QuillNotebookChangesNotice
                        notebookId={selectedNotebook}
                        markdown={getMarkdownNotebookMarkdown(notebook.content)}
                    />
                )}
                <div className="ms-auto">
                    <QuillNotebookPresence shortId={selectedNotebook} />
                </div>
            </div>
            <div className="flex min-h-0 flex-1 flex-col overflow-y-auto">
                <Notebook
                    key={selectedNotebook}
                    shortId={selectedNotebook}
                    editable={!notebook?.is_template}
                    documentLayout
                />
            </div>
        </div>
    )
}
