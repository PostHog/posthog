import { useValues } from 'kea'

import { useSelfDrivingSpacesEnabled } from '../selfDrivingSpaces'
import { spacesListLogic } from '../spacesListLogic'

export interface ScoutRosterSpaceNoteProps {
    spaceId: string | null | undefined
}

function ResolvedScoutRosterSpaceNote({ spaceId }: { spaceId: string }): JSX.Element | null {
    const { spaces } = useValues(spacesListLogic)
    const space = spaces.find((candidate) => candidate.id === spaceId) ?? null

    if (!space) {
        return null
    }

    return (
        <span className="inline-flex min-w-0 max-w-full items-center gap-x-1.5">
            <span aria-hidden className="shrink-0">
                ·
            </span>
            <span className="min-w-0 truncate" title={space.name} data-attr="inbox-scout-card-space">
                {`In ${space.name}`}
            </span>
        </span>
    )
}

export function ScoutRosterSpaceNote({ spaceId }: ScoutRosterSpaceNoteProps): JSX.Element | null {
    const spacesEnabled = useSelfDrivingSpacesEnabled()
    if (!spacesEnabled || !spaceId) {
        return null
    }
    return <ResolvedScoutRosterSpaceNote spaceId={spaceId} />
}
