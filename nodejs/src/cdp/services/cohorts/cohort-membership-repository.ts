// pinned: stored as the event of every cohort-triggered run, which workflow steps and logs read
export const COHORT_MEMBERSHIP_CHANGED_EVENT = '$cohort_membership_changed'

export const COHORT_MEMBERSHIP_VERSION_PROPERTY = '$membership_version'

export interface CohortMembershipRepository {
    getMemberCohortIds(teamId: number, personUuid: string): Promise<number[]>

    getCohortMembership(
        teamId: number,
        personUuid: string,
        cohortId: number,
        sinceVersion?: string
    ): Promise<StoredCohortMembership | null>
}

export interface StoredCohortMembership {
    inCohort: boolean
    caughtUp: boolean | null
}
