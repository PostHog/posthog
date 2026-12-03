import { Skeleton } from '@posthog/quill'

import { LemonSkeleton } from 'lib/lemon-ui/LemonSkeleton'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

/** Placeholder for a node's content while it loads. */
export function NotebookNodeSkeleton({ className }: { className?: string }): JSX.Element {
    const quillSurface = useQuillSurface()

    if (quillSurface) {
        return <Skeleton className={className || 'h-4 w-full'} />
    }

    return <LemonSkeleton className={className} />
}
