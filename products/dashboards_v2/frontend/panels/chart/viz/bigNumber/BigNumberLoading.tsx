import { Skeleton } from '@posthog/quill'

export function BigNumberLoading(): JSX.Element {
    return (
        <div className="flex flex-1 items-center justify-center" aria-busy="true">
            <Skeleton className="h-1/2 w-1/2" />
        </div>
    )
}
