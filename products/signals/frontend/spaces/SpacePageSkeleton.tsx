import { Skeleton } from '@posthog/quill'

export const SPACE_PAGE_LOADING_CONTAINER_PROPS = {
    className: 'mx-auto flex w-full max-w-4xl flex-col gap-4 px-4 py-4',
    'aria-busy': 'true' as const,
    'aria-label': 'Loading space',
}

export function SpacePageSkeleton(): JSX.Element {
    return (
        <>
            <div className="flex flex-col gap-2">
                <Skeleton className="h-8 w-56 rounded-md" />
                <Skeleton className="h-4 w-96 max-w-full rounded-md" />
            </div>
            <Skeleton className="h-9 w-full rounded-md" />
            <Skeleton className="h-40 w-full rounded-md" />
        </>
    )
}
