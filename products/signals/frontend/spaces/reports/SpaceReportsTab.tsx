import { useSelfDrivingSpacesEnabled } from '../selfDrivingSpaces'
import type { SpaceId } from '../spaceTypes'
import { SpaceReportsTabContent } from './SpaceReportsTabContent'

export interface SpaceReportsTabProps {
    spaceId: SpaceId
}

export function SpaceReportsTab({ spaceId }: SpaceReportsTabProps): JSX.Element | null {
    const spacesEnabled = useSelfDrivingSpacesEnabled()
    if (!spacesEnabled) {
        return null
    }
    return <SpaceReportsTabContent spaceId={spaceId} />
}
