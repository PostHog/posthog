import { Empty, EmptyDescription, EmptyHeader } from '@posthog/quill'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

type NotebookNodeEmptyStateProps = {
    message: string
}

export function NotebookNodeEmptyState({ message }: NotebookNodeEmptyStateProps): JSX.Element {
    const quillSurface = useQuillSurface()

    if (quillSurface) {
        return (
            <Empty className="h-full p-3">
                <EmptyHeader>
                    <EmptyDescription>{message}</EmptyDescription>
                </EmptyHeader>
            </Empty>
        )
    }

    return (
        <div className="w-full h-full flex flex-col items-center justify-center text-secondary p-3">
            <i>{message}</i>
        </div>
    )
}
