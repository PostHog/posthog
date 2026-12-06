import { Suspense } from 'react'

import { lazyWithRetry } from 'lib/utils/retryImport'

import { SPACES_LIST_CONTAINER_PROPS, SpacesListSkeleton } from './SpacesListSkeleton'

const LazySpacesListView = lazyWithRetry(() =>
    import('./SpacesList').then((module) => ({ default: module.SpacesList }))
)

export interface LazySpacesListProps {
    visible?: boolean
}

export function LazySpacesList({ visible }: LazySpacesListProps): JSX.Element {
    return (
        <Suspense
            fallback={
                <div data-quill {...SPACES_LIST_CONTAINER_PROPS}>
                    <SpacesListSkeleton />
                </div>
            }
        >
            <LazySpacesListView visible={visible} />
        </Suspense>
    )
}
