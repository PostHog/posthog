import { useActions, useValues } from 'kea'

import { Chip, ChipClose } from '@posthog/quill'

import { SpaceFilterChip } from '../../../spaces/reports/SpaceFilterChip'
import { useSelfDrivingSpacesEnabled } from '../../../spaces/selfDrivingSpaces'
import { INBOX_CREATED_WINDOW_OPTIONS, inboxPriorityFilterLabel, inboxSourceFilterLabel } from '../../filterOptions'
import { inboxFiltersLogic } from '../../logics/inboxFiltersLogic'

export function QuillInboxFilterChips(): JSX.Element | null {
    const spacesEnabled = useSelfDrivingSpacesEnabled()
    const {
        priorityFilter,
        activeSourceProductFilter,
        activeScoutFilter,
        activeTagFilter,
        activeCreatedWindow,
        activeSpaceId,
    } = useValues(inboxFiltersLogic)
    const { setPriorityFilter, setSourceFilter, toggleTag, setCreatedWindow } = useActions(inboxFiltersLogic)
    const window = INBOX_CREATED_WINDOW_OPTIONS.find((option) => option.value === activeCreatedWindow)
    const showSpaceChip = spacesEnabled && activeSpaceId !== null
    const chips = [
        priorityFilter.length > 0 && {
            key: 'priority',
            label: inboxPriorityFilterLabel(priorityFilter),
            onRemove: () => setPriorityFilter([]),
        },
        activeSourceProductFilter.length + activeScoutFilter.length > 0 && {
            key: 'source',
            label: inboxSourceFilterLabel(activeSourceProductFilter, activeScoutFilter),
            onRemove: () => setSourceFilter(null),
        },
        ...activeTagFilter.map((tag) => ({
            key: `tag-${tag}`,
            attr: 'tag',
            label: `Tag: ${tag}`,
            onRemove: () => toggleTag(tag),
        })),
        window && { key: 'created', label: window.label, onRemove: () => setCreatedWindow(null) },
    ].filter((chip) => !!chip)

    if (chips.length === 0 && !showSpaceChip) {
        return null
    }
    return (
        <div className="-mb-2 flex flex-wrap items-center gap-1.5" data-attr="inbox-filter-chips">
            {chips.map((chip) => (
                <Chip key={chip.key}>
                    <span>{chip.label}</span>
                    <ChipClose
                        aria-label={`Remove the filter ${chip.label}`}
                        onClick={chip.onRemove}
                        data-attr={`inbox-filter-chip-remove-${'attr' in chip ? chip.attr : chip.key}`}
                    />
                </Chip>
            ))}
            {showSpaceChip && activeSpaceId && <SpaceFilterChip spaceId={activeSpaceId} />}
        </div>
    )
}
