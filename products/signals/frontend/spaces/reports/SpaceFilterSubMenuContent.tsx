import { useActions, useValues } from 'kea'

import { DropdownMenuRadioGroup, DropdownMenuRadioItem, FilterSubMenu } from '@posthog/quill'

import type { SpaceApi } from 'products/signals/frontend/generated/api.schemas'

import { inboxFiltersLogic } from '../../inbox/logics/inboxFiltersLogic'
import { spacesListLogic } from '../spacesListLogic'
import { type SpaceFilterMenuStatus, SpaceFilterSubMenuStatus } from './SpaceFilterSubMenuStatus'

const ALL_SPACES = 'all'

function resolveSpaceFilterLabel(
    activeSpaceId: string | null,
    spaces: readonly SpaceApi[],
    spacesLoading: boolean
): string {
    if (!activeSpaceId) {
        return 'All spaces'
    }
    const selectedSpace = spaces.find((space) => space.id === activeSpaceId)
    if (selectedSpace) {
        return selectedSpace.name
    }
    return spacesLoading ? 'Loading…' : 'Unknown space'
}

function resolveSpaceFilterStatus(params: {
    spacesCount: number
    spacesLoaded: boolean
    spacesLoading: boolean
    spacesUnavailable: boolean
}): SpaceFilterMenuStatus {
    if ((!params.spacesLoaded && !params.spacesUnavailable) || (params.spacesLoading && params.spacesCount === 0)) {
        return 'loading'
    }
    if (params.spacesUnavailable) {
        return params.spacesCount === 0 ? 'error' : 'refresh-error'
    }
    if (params.spacesLoaded && !params.spacesLoading && params.spacesCount === 0) {
        return 'empty'
    }
    return null
}

export function SpaceFilterSubMenuContent(): JSX.Element {
    const { activeSpaceId } = useValues(inboxFiltersLogic)
    const { setSpaceId } = useActions(inboxFiltersLogic)
    const { spaces, spacesLoaded, spacesLoading, spacesResponseLoading, spacesUnavailable } = useValues(spacesListLogic)
    const { loadSpaces } = useActions(spacesListLogic)

    const spaceLabel = resolveSpaceFilterLabel(activeSpaceId, spaces, spacesLoading)
    const status = resolveSpaceFilterStatus({
        spacesCount: spaces.length,
        spacesLoaded,
        spacesLoading,
        spacesUnavailable,
    })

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
            <SpaceFilterSubMenuStatus
                status={status}
                spacesResponseLoading={spacesResponseLoading}
                onRetry={() => loadSpaces()}
            />
        </FilterSubMenu>
    )
}
