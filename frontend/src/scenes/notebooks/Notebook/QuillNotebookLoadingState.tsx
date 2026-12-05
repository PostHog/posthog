import { Skeleton } from '@posthog/quill'

export function QuillNotebookLoadingState(): JSX.Element {
    return (
        <div className="flex flex-col gap-3 px-6 py-4" aria-busy="true">
            <Skeleton className="h-7 w-1/2" />
            <Skeleton className="h-4 w-1/3" />
            <Skeleton className="h-4 w-full" />
            <Skeleton className="h-4 w-5/6" />
        </div>
    )
}
