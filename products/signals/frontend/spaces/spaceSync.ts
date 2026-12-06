import { getContext } from 'kea'

import { spaceOverviewLogic } from './overview/spaceOverviewLogic'
import { isSpacesGateAndTeamActive } from './selfDrivingSpaces'
import { spaceLogic } from './spaceLogic'
import { spacesListLogic } from './spacesListLogic'
import type { SpaceId } from './spaceTypes'

export type SpaceChangeKind = 'report_status' | 'report_membership' | 'spec_state' | 'spec_created'

export interface SpaceSyncCheckOptions {
    requestContext?: ReturnType<typeof getContext>
    expectedTeamId?: number | null
}

export function refreshSpaceSurfaces(
    spaceIds: SpaceId | readonly SpaceId[],
    kind: SpaceChangeKind,
    options?: SpaceSyncCheckOptions
): void {
    if (!isSpacesGateAndTeamActive(options?.requestContext, options?.expectedTeamId)) {
        return
    }
    const uniqueIds = new Set(Array.isArray(spaceIds) ? spaceIds : [spaceIds])
    if (uniqueIds.size === 0) {
        return
    }
    for (const spaceId of uniqueIds) {
        spaceLogic.findMounted({ spaceId })?.actions.loadSpace()
        const overview = spaceOverviewLogic.findMounted({ spaceId })
        if (overview) {
            if (kind === 'report_membership' || kind === 'report_status') {
                overview.actions.loadRecentReports()
                overview.actions.loadNeedsYouReports()
            } else if (kind === 'spec_state' || kind === 'spec_created') {
                overview.actions.loadProposedSpecs()
            }
        }
    }
    spacesListLogic.findMounted()?.actions.loadSpaces()
}
