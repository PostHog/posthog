import { Skeleton } from '@posthog/quill'

import { SPACES_LABEL } from '../inbox/types'

export const SPACES_LIST_CONTAINER_PROPS = {
    className: '@container/spaces-list mx-auto flex w-full max-w-4xl flex-col gap-4 px-4 py-5',
    'data-attr': 'inbox-spaces-list',
} as const

export function SpacesListSkeleton(): JSX.Element {
    return (
        <div className="flex flex-col gap-2" aria-busy="true" aria-label={`Loading ${SPACES_LABEL}`}>
            {[0, 1, 2, 3].map((row) => (
                <Skeleton key={row} className="h-14 w-full rounded-md" />
            ))}
        </div>
    )
}
