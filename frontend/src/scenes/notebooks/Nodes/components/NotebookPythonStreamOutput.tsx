import clsx from 'clsx'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import type { NotebookNodeSQLV2Result } from '../NotebookNodeSQLV2'

/** A Python cell's printed stdout, stderr and rendered images. */
export function NotebookPythonStreamOutput({ result }: { result: NotebookNodeSQLV2Result }): JSX.Element {
    const quillSurface = useQuillSurface()
    return (
        <div
            data-quill={quillSurface ? '' : undefined}
            className="shrink-0 space-y-2 px-2 py-2"
            onClick={(event) => event.stopPropagation()}
        >
            {result.stdout ? (
                <pre className="text-xs font-mono whitespace-pre-wrap select-text m-0">{result.stdout}</pre>
            ) : null}
            {result.stderr ? (
                <pre
                    className={clsx(
                        'text-xs font-mono whitespace-pre-wrap select-text m-0',
                        quillSurface ? 'text-destructive-foreground' : 'text-danger'
                    )}
                >
                    {result.stderr}
                </pre>
            ) : null}
            {result.media?.map((item, index) => (
                <img
                    key={index}
                    src={`data:${item.mime_type};base64,${item.data}`}
                    alt="Python output"
                    className="max-w-full rounded border border-border bg-white"
                />
            ))}
        </div>
    )
}
