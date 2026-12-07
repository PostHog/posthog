import { EXIT_USAGE, HogError } from '@/core/errors'
import { escapeControls } from '@/core/output'
import { joinList } from '@/core/text'
import { sameHost } from '@/posthog/host'

import { listedProducts } from './agents-md'
import { productLabel, type ProductId } from './products'
import type { SetupResult } from './result'
import { runNext, type SetupRun } from './setup-run'
import { SETUP_COMMAND, STEP_IDS, updateState, type SetupState } from './state'
import { login } from './steps/02-login'
import { enableProducts, recordIntents } from './steps/03-project'
import { fillInstallContext } from './steps/05-install'

type Adding = NonNullable<SetupState['adding']>

function union(...lists: (readonly ProductId[])[]): ProductId[] {
    return [...new Set(lists.flat())]
}

function labels(ids: readonly ProductId[]): string {
    return joinList(ids.map(productLabel), 'and')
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
// has the products. A folder set up on another machine has no state file, and gets one that counts it as
// connected, so the resumed call comes back here.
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
    run.state = await updateState(run.ctx, run.scope, (current) => ({ ...(current ?? fresh), adding }))
}

async function handOff(run: SetupRun, adding: Adding): Promise<SetupResult> {
    const { ctx, scope } = run
    const ids = adding.products
    await remember(run, adding)
    if (!(await login.isDone?.(run))) {
        const stop = await login.advance(run)
        if (stop) {
            return run.stopped('login', stop)
        }
    }

    const [products, listedBefore] = await Promise.all([
        run.products(),
        listedProducts(ctx.runtime, scope.folder),
        recordIntents(run, ids),
        fillInstallContext(run),
    ])
    await run.writeFinalBlock(union(listedBefore, run.state?.products ?? [], ids))
    run.state = await updateState(ctx, scope, (state) => state && { ...state, adding: { ...adding, handedOff: true } })

    const { projectId } = adding
    return run.stopped('products', {
        code: 'setup_products_read',
        next: {
            kind: 'read',
            read: ids.flatMap((id) => products.find((product) => product.id === id)?.command ?? []),
            command: SETUP_COMMAND,
            instructions: `PostHog is already set up in this folder, so hog won't install it again. Run each command in \`next.read\` and read what it returns in full. If the app's PostHog project token isn't \`context.token\`, don't change it and don't run \`${SETUP_COMMAND}\`: tell the user the app sends to a different PostHog project than project ${projectId}, ask which one the app should use, and end your turn. Otherwise set each product up in the app as its skill describes, keeping the PostHog code and token the app already has. Then run \`${SETUP_COMMAND}\` to turn on ${labels(ids)} in project ${projectId}.`,
        },
    })
}

// The agent has the skills and found the app's token is for this project, so hog turns the products
// on. A product hog couldn't turn on stays out of the state file, so a later `--products` tries again.
async function turnOn(run: SetupRun, adding: Adding): Promise<void> {
    const failed = await enableProducts(run, adding.products)
    const added = adding.products.filter((id) => !failed.includes(id))
    run.state = await updateState(
        run.ctx,
        run.scope,
        (state) => state && { ...state, products: union(state.products, added), adding: undefined }
    )
    run.ctx.telemetry.capture('hog setup products added', { products: added })
}

// `--products` in a folder where PostHog is already set up, whoever set it up and however. The first call
// hands the agent the product skills, and the next one turns the products on. Returns undefined when
// there is nothing more to say than that the folder is connected.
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

    // Products asked for another project, as on another branch, don't carry over.
    const pending = saved && sameHost(saved.host, host) && saved.projectId === String(projectId) ? saved : undefined
    const products = union(pending?.products ?? [], asked)
    if (products.length === 0) {
        return undefined
    }

    const handingOff = !pending?.handedOff || products.length > pending.products.length
    if (!run.input.next) {
        const action = handingOff
            ? `add ${labels(products)} to this folder's PostHog setup`
            : `turn on ${labels(products)}`
        return run.stopped('products', runNext('setup_products_pending', `Run \`${SETUP_COMMAND}\` to ${action}.`))
    }
    if (handingOff || pending === undefined) {
        return handOff(run, { host, projectId: String(projectId), products, handedOff: false })
    }

    await turnOn(run, pending)
    return undefined
}
