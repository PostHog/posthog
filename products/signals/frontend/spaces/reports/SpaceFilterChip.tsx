import { useActions, useValues } from 'kea'

import { Chip, ChipClose } from '@posthog/quill'

import { inboxFiltersLogic } from '../../inbox/logics/inboxFiltersLogic'
import { spacesListLogic } from '../spacesListLogic'
import type { SpaceId } from '../spaceTypes'

export interface SpaceFilterChipProps {
    spaceId: SpaceId
}

export function SpaceFilterChip({ spaceId }: SpaceFilterChipProps): JSX.Element {
    const { setSpaceId } = useActions(inboxFiltersLogic)
    const { spaces, spacesLoading } = useValues(spacesListLogic)

    const space = spaces.find((candidate) => candidate.id === spaceId) ?? null
    const spaceName = space ? space.name : spacesLoading ? 'Loading…' : 'Unknown space'
    const label = `Space: ${spaceName}`

    return (
        <Chip className="max-w-full min-w-0 shrink overflow-hidden" data-attr="inbox-filter-chip-space">
            <span className="min-w-0 flex-1 truncate" title={label}>
                {label}
            </span>
            <ChipClose
                className="shrink-0"
                aria-label={`Remove the filter ${label}`}
                onClick={() => setSpaceId(null)}
                data-attr="inbox-filter-chip-remove-space"
            />
        </Chip>
    )
}
