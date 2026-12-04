import { z } from 'zod'

import { SKILL_COMMANDS } from '@/core/skill-commands'
import { withoutPosthogPrefix } from '@/core/text'
import { INGESTION_HOSTS, regionOf } from '@/posthog/host'
import { ProjectTokenSchema } from '@/posthog/tokens'

import { INSTALL_SKILL, type Product } from '../products'
import { runNext, type SetupRun, type Step } from '../setup-run'
import { hasRead, SETUP_COMMAND, type SkillFile } from '../state'

export const SKILL_READ: SkillFile = { skill: INSTALL_SKILL, path: 'SKILL.md' }
export const RULES_READ: SkillFile = { skill: INSTALL_SKILL, path: 'references/COMMANDMENTS.md' }

const ProjectSchema = z.looseObject({ api_token: ProjectTokenSchema })

// Most apps that already have PostHog were set up without hog, so nothing on this machine says which
// project they send to. The person can approve another project than the app's, and the verify step
// can't tell, because it counts every event in the approved project.
const EXISTING_INSTALL =
    " If the app already has PostHog, keep its code as it is. If the app's project token isn't `context.token`, don't change it: tell the user the app sends to a different PostHog project than the one they approved, ask which one the app should use, and end your turn."

export function readCommand({ skill, path }: SkillFile): string {
    const name = withoutPosthogPrefix(skill)
    return path === 'SKILL.md' ? SKILL_COMMANDS.read(name) : SKILL_COMMANDS.read(name, path)
}

export async function fillInstallContext(run: SetupRun): Promise<void> {
    const [{ host }, api] = await Promise.all([run.requireLogin(), run.api()])
    const project = await api.get('', ProjectSchema)
    const region = regionOf(host)

    run.context.token = project.api_token
    run.context.apiHost = region ? INGESTION_HOSTS[region] : host
}

async function productReads(run: SetupRun): Promise<Product[]> {
    const products = await run.productsContext()
    return products.filter((product) => product.chosen && product.id !== 'product-analytics')
}

function productNote(picked: readonly Product[]): string {
    if (picked.length === 0) {
        return ''
    }
    const skills = picked.map((product) => `${product.label} with \`${product.command}\``).join(', ')
    return ` The user picked more products. Once PostHog is installed, read the skill for each one in full, or the skill its search finds, and set the product up in the app and in PostHog as it describes: ${skills}.`
}

const INSTALLED_QUESTION = 'Is PostHog installed in this app?'

// `hog skills read` records the reads. Both files count only when read whole.
export const install: Step = {
    summary: () => 'Installed PostHog',

    async advance(run) {
        await fillInstallContext(run)

        const { state } = run
        const read = state !== undefined && hasRead(state, SKILL_READ) && hasRead(state, RULES_READ)
        const prompts = run.input.next ? run.ctx.prompts : undefined
        const installed = prompts
            ? await prompts.confirm(INSTALLED_QUESTION, { initialValue: false })
            : read && run.startedOn('install')
        if (installed) {
            await run.complete('install')
            return undefined
        }

        const picked = await productReads(run)
        const installText = `Install PostHog in this app as the skill describes, with \`context.token\` and \`context.apiHost\`.${EXISTING_INSTALL}${productNote(picked)} Then run \`${SETUP_COMMAND}\`.`
        if (read) {
            return runNext('setup_install_pending', installText)
        }

        return {
            code: 'setup_skill_not_read',
            next: {
                kind: 'read',
                read: [readCommand(SKILL_READ), readCommand(RULES_READ), ...picked.map((product) => product.command)],
                command: SETUP_COMMAND,
                instructions: `Run ${picked.length > 0 ? 'the first two commands' : 'both commands'} and read each file in full, without \`--lines\`. ${installText}`,
            },
        }
    },
}
