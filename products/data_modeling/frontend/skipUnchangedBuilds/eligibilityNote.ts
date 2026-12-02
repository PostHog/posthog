import { capitalizeFirstLetter } from 'lib/utils/strings'

import type { NodeSkipUnchangedEligibilityApi } from 'products/data_modeling/frontend/generated/api.schemas'

export type EligibilityNote =
    | { kind: 'checking'; text: string }
    | { kind: 'failed'; text: string }
    | { kind: 'ineligible'; text: string }
    | { kind: 'warning'; text: string }

export function eligibilityNote(
    eligibility: NodeSkipUnchangedEligibilityApi | null,
    eligibilityLoading: boolean,
    eligibilityFailed: boolean
): EligibilityNote | null {
    if (eligibilityLoading) {
        return { kind: 'checking', text: 'Checking whether this model can skip a rebuild…' }
    }
    if (eligibilityFailed) {
        return {
            kind: 'failed',
            text: "Couldn't check whether this model can skip a rebuild. Check that its query runs, then reload the page.",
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
