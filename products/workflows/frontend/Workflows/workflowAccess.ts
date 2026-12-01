import { accessLevelSatisfied } from 'lib/utils/accessControlUtils'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { HogFlow } from './hogflows/types'

export function hasEditAccess(userAccessLevel: AccessControlLevel | null): boolean {
    return (
        !userAccessLevel ||
        accessLevelSatisfied(AccessControlResourceType.Workflow, userAccessLevel, AccessControlLevel.Editor)
    )
}

export function canEditWorkflow(workflow: HogFlow | null, userAccessLevel: AccessControlLevel | null): boolean {
    return workflow?.status !== 'archived' && hasEditAccess(userAccessLevel)
}
