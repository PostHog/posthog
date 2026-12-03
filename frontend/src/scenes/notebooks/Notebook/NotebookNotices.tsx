import { useActions, useValues } from 'kea'

import { LemonBanner } from 'lib/lemon-ui/LemonBanner'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { SCRATCHPAD_NOTEBOOK } from '~/models/notebooksModel'

import { notebookLogic } from './notebookLogic'
import { QuillNotebookCallout } from './QuillNotebookCallout'

export function NotebookNotices({ shortId }: { shortId: string }): JSX.Element {
    const { isTemplate } = useValues(notebookLogic)
    const { duplicateNotebook } = useActions(notebookLogic)
    const quillSurface = useQuillSurface()

    return (
        <>
            {isTemplate &&
                (quillSurface ? (
                    <QuillNotebookCallout
                        actionLabel="Create copy"
                        onAction={duplicateNotebook}
                        dataAttr="notebook-template-create-copy"
                    >
                        <b>This is a template.</b> You can create a copy of it to edit and use as your own.
                    </QuillNotebookCallout>
                ) : (
                    <LemonBanner
                        type="info"
                        action={{
                            onClick: duplicateNotebook,
                            children: 'Create copy',
                        }}
                        className="mb-6"
                    >
                        <b>This is a template.</b> You can create a copy of it to edit and use as your own.
                    </LemonBanner>
                ))}
            {shortId === SCRATCHPAD_NOTEBOOK.short_id ? (
                quillSurface ? (
                    <QuillNotebookCallout
                        actionLabel="Convert to notebook"
                        onAction={duplicateNotebook}
                        dataAttr="notebook-scratchpad-convert"
                    >
                        This is your scratchpad. Only you can see it, and it's kept only in this browser. Gather ideas
                        here, then turn it into a saved notebook.
                    </QuillNotebookCallout>
                ) : (
                    <LemonBanner
                        type="info"
                        action={{
                            children: 'Convert to notebook',
                            onClick: duplicateNotebook,
                        }}
                        className="mb-6"
                    >
                        This is your scratchpad. It is only visible to you and is persisted only in this browser. It's a
                        great place to gather ideas before turning into a saved Notebook!
                    </LemonBanner>
                )
            ) : null}
        </>
    )
}
