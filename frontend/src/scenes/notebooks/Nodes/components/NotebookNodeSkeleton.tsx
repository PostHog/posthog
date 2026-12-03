import { Skeleton } from '@posthog/quill'

import { LemonSkeleton } from 'lib/lemon-ui/LemonSkeleton'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

/** Placeholder for a node's content while it loads. */
export function NotebookNodeSkeleton({ className }: { className?: string }): JSX.Element {
    const quillSurface = useQuillSurface()

    if (quillSurface) {
        // Skeleton merges Tailwind classes, so the caller's size overrides this default
        return <Skeleton className={`h-4 w-full ${className ?? ''}`} />
    }

    return <LemonSkeleton className={className} />
}
