import { useMountedLogic } from 'kea'
import { Suspense } from 'react'

import { Skeleton } from '@posthog/quill'

import { lazyWithRetry } from 'lib/utils/retryImport'

import { spaceLogic } from './spaceLogic'
import { SPACE_PAGE_LOADING_CONTAINER_PROPS, SpacePageSkeleton } from './SpacePageSkeleton'
import type { SpaceId } from './spaceTypes'

const LazySpacePageView = lazyWithRetry(() => import('./SpacePage').then((module) => ({ default: module.SpacePage })))

export interface LazySpacePageProps {
    spaceId: SpaceId
}

export function LazySpacePage({ spaceId }: LazySpacePageProps): JSX.Element {
    useMountedLogic(spaceLogic({ spaceId }))

    return (
        <Suspense
            fallback={
                <div data-quill {...SPACE_PAGE_LOADING_CONTAINER_PROPS}>
                    <div>
                        <Skeleton className="h-6 w-19 rounded-sm" />
                    </div>
                    <SpacePageSkeleton />
                </div>
            }
        >
            <LazySpacePageView spaceId={spaceId} />
        </Suspense>
    )
}
