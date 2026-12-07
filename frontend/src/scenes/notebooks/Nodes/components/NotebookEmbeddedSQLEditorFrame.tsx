import type { CSSProperties } from 'react'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

/** Sizes an embedded SQL editor and keeps editor clicks and drags from reaching the notebook. */
export function NotebookEmbeddedSQLEditorFrame({
    className,
    style,
    children,
}: {
    className: string
    style: CSSProperties
    children: JSX.Element
}): JSX.Element {
    const quillSurface = useQuillSurface()

    return (
        <div
            className={className}
            // eslint-disable-next-line react/forbid-dom-props
            style={style}
            onMouseDown={(event) => event.stopPropagation()}
            onDragStart={(event) => event.stopPropagation()}
            // The SQL editor is LemonUI; under quill it needs PostHog's colour tokens back.
            data-not-quill={quillSurface || undefined}
        >
            {children}
        </div>
    )
}
