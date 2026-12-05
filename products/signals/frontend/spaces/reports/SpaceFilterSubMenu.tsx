import { useActions, useValues } from 'kea'

import { Button, DropdownMenuRadioGroup, DropdownMenuRadioItem, FilterSubMenu, Text } from '@posthog/quill'

import { inboxFiltersLogic } from '../../inbox/logics/inboxFiltersLogic'
import { spacesListLogic } from '../spacesListLogic'

const ALL_SPACES = 'all'

export function SpaceFilterSubMenu(): JSX.Element {
    const { activeSpaceId } = useValues(inboxFiltersLogic)
    const { setSpaceId } = useActions(inboxFiltersLogic)
    const { spaces, spacesLoaded, spacesLoading, spacesResponseLoading, spacesUnavailable } = useValues(spacesListLogic)
    const { loadSpaces } = useActions(spacesListLogic)

    const selectedSpace = activeSpaceId ? (spaces.find((space) => space.id === activeSpaceId) ?? null) : null
    const spaceLabel = !activeSpaceId
        ? 'All spaces'
        : selectedSpace
          ? selectedSpace.name
          : spacesLoading
            ? 'Loading…'
            : 'Unknown space'

    return (
        <FilterSubMenu label="Space" value={spaceLabel} active={activeSpaceId !== null} dataAttr="inbox-space-filter">
            <DropdownMenuRadioGroup
                value={activeSpaceId ?? ALL_SPACES}
                onValueChange={(value) => setSpaceId(value === ALL_SPACES ? null : String(value))}
            >
                <DropdownMenuRadioItem value={ALL_SPACES} data-attr="inbox-space-filter-option-all">
                    All spaces
                </DropdownMenuRadioItem>
                {spaces.map((space) => (
                    <DropdownMenuRadioItem key={space.id} value={space.id} data-attr="inbox-space-filter-option">
                        {space.name}
                    </DropdownMenuRadioItem>
                ))}
            </DropdownMenuRadioGroup>
            {((!spacesLoaded && !spacesUnavailable) || (spacesLoading && spaces.length === 0)) && (
                <Text
                    size="xs"
                    variant="muted"
                    role="status"
                    render={<div className="px-2 py-1.5" />}
                    data-attr="inbox-space-filter-loading"
                >
                    Loading spaces…
                </Text>
            )}
            {spacesUnavailable && spaces.length === 0 && (
                <div
                    className="flex items-center justify-between gap-2 px-2 py-1.5"
                    data-attr="inbox-space-filter-error"
                >
                    <Text size="xs" variant="muted" render={<span />}>
                        Couldn&apos;t load spaces.
                    </Text>
                    <Button
                        size="sm"
                        variant="outline"
                        loading={spacesResponseLoading}
                        onClick={() => loadSpaces()}
                        data-attr="inbox-space-filter-retry"
                    >
                        Try again
                    </Button>
                </div>
            )}
            {spacesUnavailable && spaces.length > 0 && (
                <div
                    className="flex items-center justify-between gap-2 px-2 py-1.5"
                    role="alert"
                    data-attr="inbox-space-filter-refresh-error"
                >
                    <Text size="xs" variant="muted" render={<span />}>
                        Couldn&apos;t refresh spaces.
                    </Text>
                    <Button
                        size="sm"
                        variant="outline"
                        loading={spacesResponseLoading}
                        onClick={() => loadSpaces()}
                        data-attr="inbox-space-filter-retry"
                    >
                        Try again
                    </Button>
                </div>
            )}
            {spacesLoaded && !spacesLoading && !spacesUnavailable && spaces.length === 0 && (
                <Text
                    size="xs"
                    variant="muted"
                    render={<div className="px-2 py-1.5" />}
                    data-attr="inbox-space-filter-empty"
                >
                    No spaces yet
                </Text>
            )}
        </FilterSubMenu>
    )
}
