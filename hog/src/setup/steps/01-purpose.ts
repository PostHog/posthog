import { EXIT_USAGE, HogError } from '@/core/errors'
import { REGION_CHOICES, REGIONS, regionOf, type Host, type RegionId } from '@/posthog/host'
import { fallbackHost, readSettings } from '@/posthog/settings'

import { PRODUCT_IDS, productLabel, type ProductId } from '../products'
import type { SetupInput } from '../result'
import type { SetupRun, Step } from '../setup-run'
import { SETUP_COMMAND } from '../state'

const QUESTION = 'What do you want to use PostHog for?'
const COMMAND = `${SETUP_COMMAND} --reason "<what the project uses PostHog for>" --products <id,id>`

const SENT_NOTICE = 'hog sends your answer to PostHog to improve setup.'
const KEPT_NOTICE = 'Your answer stays on this machine.'
const SENT_TO_AGENT =
    "Tell the user the reason you passed, that hog sent it to PostHog to improve setup, and that `HOG_NO_TELEMETRY=1` turns off hog's telemetry."

function instructions(region: string): string {
    return [
        "Don't ask the user what PostHog is for. Work it out from the conversation and the code.",
        `Run \`${COMMAND}\` with a short reason and the matching products in \`context.products\`.`,
        'If nothing points to a product, pass `--products product-analytics`.',
        'Session replay records what everyone who uses the app does, so pass `session-replay` only when the user asked for it.',
        'Otherwise leave it out, because the message at the end of setup offers it.',
        region,
    ]
        .filter(Boolean)
        .join(' ')
}

function regionInstructions(named: Host | undefined, lastLogin: Host | undefined): string {
    if (named !== undefined) {
        return ''
    }
    return lastLogin === undefined
        ? 'hog logs in to US Cloud unless you add `--region eu`. Add it only if the user already asked for the EU. The login step tells you how to offer the other region.'
        : `hog logs in to ${lastLogin}, where the user last logged in with hog, unless you add \`--region us\` or \`--region eu\`. Add it only if the user already asked for the other region.`
}

type Answers = Pick<SetupInput, 'reason' | 'products' | 'region'>

// A person at the terminal answers what the options left out. The region is asked only when nothing
// names a host.
async function askAtTerminal(run: SetupRun, given: Answers, needsRegion: boolean): Promise<Answers> {
    const prompts = run.input.next ? run.ctx.prompts : undefined
    if (!prompts) {
        return given
    }

    const help = run.ctx.telemetry.isEnabled ? SENT_NOTICE : KEPT_NOTICE
    const reason =
        given.reason ??
        (await prompts.text(QUESTION, {
            help,
            validate: (value) => (value.trim() ? undefined : 'Write a few words about it.'),
        }))

    const products = await run.products()
    const picked =
        given.products ??
        (await prompts.multiselect<ProductId>(
            'Which PostHog products do you want to start with?',
            products.map(({ id, label, description }) => ({ value: id, label, hint: description })),
            { help: 'Press Space to select a product and Enter to continue.' }
        ))

    const region =
        given.region ??
        (needsRegion
            ? await prompts.select<RegionId>('Where should your PostHog data be hosted?', REGION_CHOICES, {
                  help: "If you already have an account, pick where it's hosted. EU Cloud keeps your data in the EU.",
              })
            : undefined)

    return { reason, products: picked, region }
}

export const purpose: Step = {
    isDone: async (run) => run.state !== undefined,

    summary: (run) => {
        const picked = (run.state?.products ?? []).map(productLabel)
        return picked.length > 0 ? `Picked ${picked.join(', ')}` : 'Said what PostHog is for'
    },

    async advance(run) {
        const { ctx, input } = run
        const named = await run.namedHost()
        const lastLogin = named === undefined ? fallbackHost(await readSettings(ctx.runtime)) : undefined
        const given = { reason: input.reason, products: input.products, region: input.region }
        const { reason, products, region } = await askAtTerminal(
            run,
            given,
            named === undefined && lastLogin === undefined
        )

        if (reason === undefined || products === undefined) {
            if (Object.values(given).some((answer) => answer !== undefined)) {
                const missing = reason === undefined ? '--reason' : '--products'
                throw new HogError(
                    'setup_needs_answers',
                    `Pass ${missing} too.`,
                    `Run \`${COMMAND}\` with both. Product IDs: ${PRODUCT_IDS.join(', ')}.`,
                    EXIT_USAGE
                )
            }

            run.context.products = await run.productsContext()
            if (lastLogin !== undefined) {
                run.context.lastLoginHost = lastLogin
            }
            return {
                code: 'setup_needs_answers',
                next: {
                    kind: 'run',
                    command: COMMAND,
                    instructions: instructions(regionInstructions(named, lastLogin)),
                },
            }
        }

        const host = named ?? (region === undefined ? lastLogin : REGIONS[region]) ?? REGIONS.us
        const hostPicked =
            named !== undefined || region !== undefined ? undefined : lastLogin === undefined ? 'default' : 'last_login'
        run.state = {
            folder: run.scope.folder,
            startedAt: ctx.runtime.now(),
            reason,
            products,
            host,
            hostPicked,
            reads: [],
            completed: [],
        }

        // The reason is free text, so every way it reaches hog says that hog sends it: the question at
        // a terminal, the `--reason` help, and the instructions this run gives an agent.
        ctx.telemetry.capture('hog setup started', { reason, products, region: regionOf(host) ?? null })
        if (ctx.telemetry.isEnabled && ctx.prompts === undefined) {
            run.extraInstructions.push(SENT_TO_AGENT)
        }
        await run.complete('purpose')

        return undefined
    },
}
