import { AnyPropertyFilter } from '~/types'

import { RealtimeCohortStatusApi } from 'products/workflows/frontend/generated/api.schemas'

import { isCohortInclusion } from '../../../Broadcasts/audience/audienceList'

export const REALTIME_COHORT_STATUS_POLL_MS = 10000

export function isRealtimeCohortUnresolved(status: RealtimeCohortStatusApi | null | undefined): boolean {
    return !!status && status.state !== 'ready'
}

export function keepOnlyRealtimeCohort(properties: AnyPropertyFilter[], cohortId: number): AnyPropertyFilter[] | null {
    const cohort = properties.find((property) => isCohortInclusion(property) && Number(property.value) === cohortId)
    return cohort && properties.length > 1 ? [cohort] : null
}

export function isRealtimeCohortCalculating(status: RealtimeCohortStatusApi | null | undefined): boolean {
    return status?.state === 'building' || status?.state === 'rebuilding'
}

export function realtimeCohortSendBlockedReason(
    status: RealtimeCohortStatusApi | null | undefined
): string | undefined {
    return status?.state === 'needs_attention'
        ? `Cohort '${status.name}' has a problem calculating. Open the cohort to check it.`
        : undefined
}
