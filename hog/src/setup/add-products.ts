import { EXIT_USAGE, HogError } from '@/core/errors'
import { escapeControls } from '@/core/output'
import { sameHost } from '@/posthog/host'

import { finalBlock, listedProducts, writeBlock } from './agents-md'
import { productLabel, type ProductId } from './products'
import type { SetupResult, Stop } from './result'
import type { SetupRun } from './setup-run'
import { SETUP_COMMAND, STEP_IDS, updateState, type SetupState, type StepId } from './state'
import { login } from './steps/02-login'
import { enableProducts, recordIntents } from './steps/03-project'
import { fillInstallContext } from './steps/05-install'

type Adding = NonNullable<SetupState['adding']>

function listed(items: readonly string[]): string {
    return items.length < 2 ? items.join('') : `${items.slice(0, -1).join(', ')} and ${items.at(-1)}`
}

function union(first: readonly ProductId[], second: readonly ProductId[]): ProductId[] {
    return [...new Set([...first, ...second])]
}

async function stopped(run: SetupRun, step: StepId, stop: Stop): Promise<SetupResult> {
    await run.fillLoginContext()
    return { step, status: 'in_progress', ...stop, done: run.done, context: run.context }
}

// A posthog.json for a self-hosted PostHog needs --host, or the login would go to PostHog Cloud and
// replace the folder's project.
async function hostNeeded(run: SetupRun): Promise<HogError> {
    const loaded = await run.ctx.config()
    const named = escapeControls(loaded?.config.host ?? 'another PostHog')
    // The host comes from the repository, so it stays out of the command an agent runs.
    return new HogError(
        'setup_host_needed',
        `posthog.json names project ${loaded?.config.projectId ?? 'unknown'} on ${named}, so hog needs that host to add products.`,
        `If you trust that host, run \`${SETUP_COMMAND}\` with \`--host\` set to it and the same \`--products\`.`,
        EXIT_USAGE
    )
}

// Saved before anything can stop for the person, so the `hog setup` that resumes after a login still
// has them. A folder set up on another machine gets a state file here that counts it as connected.
async function remember(run: SetupRun, adding: Adding): Promise<void> {
    const fresh: SetupState = {
        folder: run.scope.folder,
        startedAt: run.ctx.runtime.now(),
        reason: run.input.reason ?? '',
        products: [],
        host: adding.host,
        reads: [],
        completed: [...STEP_IDS],
    }
    run.state = await updateState(run.ctx, run.scope, (current) => ({ ...(current ?? run.state ?? fresh), adding }))
}

async function handOff(run: SetupRun, adding: Adding): Promise<SetupResult> {
    const ids = adding.products
    const labels = listed(ids.map(productLabel))
    if (!run.input.next) {
        return stopped(run, 'products', {
            code: 'setup_products_pending',
            next: {
                kind: 'run',
                command: SETUP_COMMAND,
                instructions: `Run \`${SETUP_COMMAND}\` to add ${labels} to this folder's PostHog setup.`,
            },
        })
    }

    await remember(run, adding)
    if ((await run.login()) === undefined) {
        const stop = await login.advance(run)
        if (stop) {
            return stopped(run, 'login', stop)
        }
    }

    const { ctx, scope } = run
    const products = await run.products()
    const [listedBefore] = await Promise.all([
        listedProducts(ctx.runtime, scope.folder, products),
        recordIntents(run, ids),
        fillInstallContext(run),
    ])
    const { host, projectId } = await run.requireLogin()
    const chosen = union(union(listedBefore, run.state?.products ?? []), ids)
    run.context.agentsMd = await writeBlock(
        ctx.runtime,
        scope.folder,
        finalBlock({ host, projectId, products, chosen })
    )
    run.state = await updateState(ctx, scope, (state) => state && { ...state, adding: { ...adding, handedOff: true } })

    return stopped(run, 'products', {
        code: 'setup_products_read',
        next: {
            kind: 'read',
            read: ids.flatMap((id) => products.find((product) => product.id === id)?.command ?? []),
            command: SETUP_COMMAND,
            instructions: `PostHog is already set up in this folder, so hog won't install it again. Run each command in \`next.read\` and read what it returns in full. If the app's PostHog project token isn't \`context.token\`, don't change it and don't run \`${SETUP_COMMAND}\`: tell the user the app sends to a different PostHog project than project ${projectId}, ask which one the app should use, and end your turn. Otherwise set each product up in the app as its skill describes, keeping the PostHog code and token the app already has. Then run \`${SETUP_COMMAND}\` to turn on ${labels} in project ${projectId}.`,
        },
    })
}

// The agent has the skills and found the app's token is for this project, so hog turns the products
// on. A product hog couldn't turn on stays out of the state file, so a later `--products` tries again.
async function turnOn(run: SetupRun, adding: Adding): Promise<SetupResult | undefined> {
    if (!run.input.next) {
        return stopped(run, 'products', {
            code: 'setup_products_pending',
            next: {
                kind: 'run',
                command: SETUP_COMMAND,
                instructions: `Run \`${SETUP_COMMAND}\` to turn on ${listed(adding.products.map(productLabel))}.`,
            },
        })
    }

    const failed = await enableProducts(run, adding.products)
    const added = adding.products.filter((id) => !failed.includes(id))
    run.state = await updateState(
        run.ctx,
        run.scope,
        (state) => state && { ...state, products: union(state.products, added), adding: undefined }
    )
    run.ctx.telemetry.capture('hog setup products added', { products: added })
    return undefined
}

// `--products` in a folder where PostHog is already set up, whoever set it up and however. Returns
// undefined when there is nothing to add, so the caller reports the folder as connected.
export async function addProducts(run: SetupRun): Promise<SetupResult | undefined> {
    const have = run.state?.products ?? []
    const asked = (run.input.products ?? []).filter((id) => !have.includes(id))
    const saved = run.state?.adding
    if (asked.length === 0 && saved === undefined) {
        return undefined
    }

    const { host, projectId } = await run.target()
    if (projectId === undefined) {
        if (asked.length > 0) {
            throw await hostNeeded(run)
        }
        return undefined
    }

    const target = { host, projectId: String(projectId) }
    // Products asked for another project, as on another branch, don't carry over.
    const pending = saved && sameHost(saved.host, host) && saved.projectId === target.projectId ? saved : undefined
    const fresh = asked.filter((id) => !pending?.products.includes(id))

    if (fresh.length > 0 || (pending && !pending.handedOff)) {
        return handOff(run, { ...target, products: union(pending?.products ?? [], fresh), handedOff: false })
    }
    return pending ? turnOn(run, pending) : undefined
}
