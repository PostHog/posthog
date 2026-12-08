import { type Step } from '../setup-run'
import { SETUP_COMMAND } from '../state'
import { readCommand, RULES_READ } from './05-install'

const QUESTION = 'Did you check your changes against every install rule and fix any that break one?'

export const review: Step = {
    summary: () => 'Checked the changes against the install rules',

    async advance(run) {
        const prompts = run.input.next ? run.ctx.prompts : undefined
        // Passed with the install, `--reviewed` would skip reading the rules again, so it counts only on
        // a run that starts here, after this step asked for it.
        const early = run.input.reviewed === true && !run.startedOn('review')
        const reviewed = (early ? undefined : run.input.reviewed) ?? (await prompts?.confirm(QUESTION))

        if (reviewed) {
            await run.complete('review')
            return undefined
        }

        return {
            code: 'setup_not_reviewed',
            next: {
                kind: 'read',
                read: [readCommand(RULES_READ)],
                command: `${SETUP_COMMAND} --reviewed`,
                instructions: `${early ? '`--reviewed` counts only after this step asks for it. ' : ''}Read the rules again and check your changes against each one. Fix any change that breaks a rule. Then run \`${SETUP_COMMAND} --reviewed\`.`,
            },
        }
    },
}
