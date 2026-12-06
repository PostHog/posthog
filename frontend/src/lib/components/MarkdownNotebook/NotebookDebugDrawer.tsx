import { ReactNode, Suspense } from 'react'

import { LemonButton } from '@posthog/lemon-ui'
import { Button, Spinner as QuillSpinner } from '@posthog/quill'

import { Spinner } from 'lib/lemon-ui/Spinner'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

export function NotebookDebugDrawer({
    id,
    isLogging,
    onToggleLogging,
    onClose,
    children,
}: {
    id: string
    isLogging: boolean
    onToggleLogging: () => void
    onClose: () => void
    /** The markdown editor; it may suspend while its code loads. */
    children: ReactNode
}): JSX.Element {
    const quillSurface = useQuillSurface()
    const logTooltip = isLogging
        ? 'Stop recording and download the log'
        : 'Record keystrokes, mouse events, and document changes into a downloadable log'

    return (
        <aside className="MarkdownNotebook__debug-drawer" id={id}>
            <div className="MarkdownNotebook__debug-drawer-header">
                <span>Markdown</span>
                {quillSurface ? (
                    <div data-quill className="flex items-center gap-1">
                        <Button
                            variant={isLogging ? 'destructive-outline' : 'outline'}
                            tooltip={logTooltip}
                            onClick={onToggleLogging}
                            data-attr="markdown-notebook-debug-log-toggle"
                        >
                            {isLogging ? 'Stop' : 'Log'}
                        </Button>
                        <Button onClick={onClose}>Close</Button>
                    </div>
                ) : (
                    <div className="flex items-center gap-1">
                        <LemonButton
                            size="xsmall"
                            type="secondary"
                            status={isLogging ? 'danger' : undefined}
                            tooltip={logTooltip}
                            onClick={onToggleLogging}
                            data-attr="markdown-notebook-debug-log-toggle"
                        >
                            {isLogging ? 'Stop' : 'Log'}
                        </LemonButton>
                        <LemonButton size="xsmall" onClick={onClose}>
                            Close
                        </LemonButton>
                    </div>
                )}
            </div>
            <div className="MarkdownNotebook__debug-markdown" aria-label="Markdown debug output">
                <Suspense
                    fallback={
                        <div className="MarkdownNotebook__debug-markdown-loading">
                            {quillSurface ? <QuillSpinner /> : <Spinner />}
                        </div>
                    }
                >
                    {children}
                </Suspense>
            </div>
        </aside>
    )
}
