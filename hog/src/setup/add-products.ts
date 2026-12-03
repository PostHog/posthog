import { finalBlock, writeBlock } from './agents-md'
import { productLabel, type ProductId } from './products'
import type { SetupResult, Stop } from './result'
import type { SetupRun } from './setup-run'
import { SETUP_COMMAND, STEP_IDS, updateState, type SetupState, type StepId } from './state'
import { login } from './steps/02-login'
import { enableProducts, recordIntents } from './steps/03-project'

function listed(items: readonly string[]): string {
    return items.length < 2 ? items.join('') : `${items.slice(0, -1).join(', ')} and ${items.at(-1)}`
}

function union(first: readonly ProductId[], second: readonly ProductId[]): ProductId[] {
    return [...new Set([...first, ...second])]
}

// The products to add to a folder that is already set up. The state file lives on one machine, so a
// teammate, or the same person on another machine, has none: then every product asked for counts as
// new. Turning a product on again changes nothing, so that costs only a request.
export function productsToAdd(run: SetupRun): ProductId[] {
    const adding = run.state?.adding ?? []
    const have = (run.state?.products ?? []).filter((id) => !adding.includes(id))
    const asked = (run.input.products ?? []).filter((id) => !have.includes(id))
    return union(adding, asked)
}

// Saves the products before anything can stop for the person, so the `hog setup` that resumes after a
// login still adds them. A folder set up on another machine gets a state file here that counts it as
// connected, as `posthog.json` and `AGENTS.md` already do.
async function remember(run: SetupRun, ids: readonly ProductId[]): Promise<void> {
    const { host } = await run.target()
    const fresh: SetupState = {
        folder: run.scope.folder,
        startedAt: run.ctx.runtime.now(),
        reason: run.input.reason ?? '',
        products: [],
        host,
        reads: [],
        completed: [...STEP_IDS],
    }

    run.state = await updateState(run.ctx, run.scope, (current) => {
        const base = current ?? run.state ?? fresh
        return { ...base, products: union(base.products, ids), adding: union(base.adding ?? [], ids) }
    })
}

async function stopped(run: SetupRun, step: StepId, stop: Stop): Promise<SetupResult> {
    await run.fillLoginContext()
    return { step, status: 'in_progress', ...stop, done: run.done, context: run.context }
}

// Adds products to a folder where PostHog is already set up, whoever set it up and however: hog logs in
// to the project in `posthog.json` if this machine has no login for it, records and turns on the
// products, rewrites the PostHog section in `AGENTS.md`, and hands the agent the product skills. The
// app already has PostHog, so there is no install, review or verify.
export async function addProducts(run: SetupRun, ids: ProductId[]): Promise<SetupResult> {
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

    await remember(run, ids)

    if ((await run.login()) === undefined) {
        const stop = await login.advance(run)
        if (stop) {
            return stopped(run, 'login', stop)
        }
    }

    await recordIntents(run, ids)
    await enableProducts(run, ids)

    const { ctx, scope } = run
    const [{ host, projectId }, products] = await Promise.all([run.requireLogin(), run.products()])
    run.context.agentsMd = await writeBlock(
        ctx.runtime,
        scope.folder,
        finalBlock({ host, projectId, products, chosen: run.state?.products ?? [] })
    )
    run.state = await updateState(ctx, scope, (state) => state && { ...state, adding: undefined })
    ctx.telemetry.capture('hog setup products added', { products: ids })

    const read = ids.flatMap((id) => products.find((product) => product.id === id)?.command ?? [])
    const enabled = run.context.enabled?.length ? ` and turned on ${listed(run.context.enabled)}` : ''

    return stopped(run, 'products', {
        code: 'setup_products_added',
        next: {
            kind: 'read',
            read,
            command: SETUP_COMMAND,
            instructions: `PostHog is already set up in this folder, so hog didn't install it again. It added ${labels} to project ${projectId}${enabled}. Run each command in \`next.read\` and read what it returns in full. Then set each product up in the app as its skill describes, and keep the PostHog code and token the app already has. Then run \`${SETUP_COMMAND}\`.`,
        },
    })
}
