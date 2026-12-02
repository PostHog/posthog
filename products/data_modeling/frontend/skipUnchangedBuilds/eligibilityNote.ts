import { ApiError } from 'lib/api'
import { capitalizeFirstLetter } from 'lib/utils/strings'

import type { NodeSkipUnchangedEligibilityApi } from 'products/data_modeling/frontend/generated/api.schemas'

/** Why the eligibility check failed: the caller can't read the view or a table it reads, its query doesn't run, or anything else. */
export type EligibilityFailure = 'denied' | 'query' | 'other'

export type EligibilityNote =
    | { kind: 'checking'; text: string }
    | { kind: 'denied'; text: string }
    | { kind: 'failed'; text: string }
    | { kind: 'ineligible'; text: string }
    | { kind: 'warning'; text: string }

export function failureOf(error: unknown): EligibilityFailure {
    if (error instanceof ApiError && error.status === 403) {
        return 'denied'
    }
    return error instanceof ApiError && error.status === 400 ? 'query' : 'other'
}

export function eligibilityNote(
    eligibility: NodeSkipUnchangedEligibilityApi | null,
    eligibilityLoading: boolean,
    failure: EligibilityFailure | null
): EligibilityNote | null {
    if (eligibilityLoading) {
        return { kind: 'checking', text: 'Checking whether this model can skip a rebuild…' }
    }
    if (failure === 'denied') {
        return {
            kind: 'denied',
            text: 'You need access to this view and to every table it reads to check whether it can skip a rebuild.',
        }
    }
    if (failure === 'query') {
        return {
            kind: 'failed',
            text: "Couldn't check whether this model can skip a rebuild, because its query doesn't run. Fix the query, then check again.",
        }
    }
    if (failure === 'other') {
        return {
            kind: 'failed',
            text: "Couldn't check whether this model can skip a rebuild. Check again in a moment.",
        }
    }
    if (eligibility && !eligibility.eligible) {
        // Some reasons clear after one run, such as an upstream model that has not run yet.
        const reason = eligibility.reason ? ` Reason: ${capitalizeFirstLetter(eligibility.reason)}.` : ''
        return { kind: 'ineligible', text: `Scheduled runs rebuild this model for now, even with this on.${reason}` }
    }
    // The backend writes the warnings as user-facing copy, so they show as they are.
    if (eligibility?.warnings.length) {
        return { kind: 'warning', text: eligibility.warnings.join(' ') }
    }
    return null
}

/** Whether checking again can change the note: a failed check, or a reason that can clear after a run. */
export function canCheckAgain(note: EligibilityNote | null): boolean {
    return note?.kind === 'failed' || note?.kind === 'ineligible'
}
