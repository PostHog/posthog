import type { WizardProgramApi } from '../generated/api.schemas'

// The registry is served by the `wizard-program-registry` flag payload, so a program with this id has to
// exist there before the billing page can start an audit.
export const WIZARD_SPEND_AUDIT_PROGRAM_ID = 'spend-audit'

// The spend audit starts from the billing page, which prices its result and shows the notebook it made.
// The Library has no view for that result, so it leaves the program out.
const WIZARD_LIBRARY_HIDDEN_PROGRAM_IDS: ReadonlySet<string> = new Set([WIZARD_SPEND_AUDIT_PROGRAM_ID])

export function isWizardLibraryProgram(program: WizardProgramApi): boolean {
    return !WIZARD_LIBRARY_HIDDEN_PROGRAM_IDS.has(program.id)
}
