import { join } from 'node:path'

import type { Context } from '@/core/context'
import { joinList } from '@/core/text'

import { addProducts } from './add-products'
import { AGENTS_FILE, blockStage } from './agents-md'
import { productLabel, type ProductId } from './products'
import type { DoneStep, EventsContext, SetupInput, SetupResult, SourceInfo } from './result'
import { completed, SetupRun, type Step } from './setup-run'
import { readState, SETUP_COMMAND, setupScope, STEP_IDS, type StepId } from './state'
import { purpose } from './steps/01-purpose'
import { login } from './steps/02-login'
import { project } from './steps/03-project'
import { agentsMd } from './steps/04-agents-md'
import { install } from './steps/05-install'
import { review } from './steps/06-review'
import { countedEvents, countEvents, countFailed, eventsContext, failedEvents, verify } from './steps/07-verify'
import { MAX_SOURCE_LINKS, sources } from './steps/08-sources'
import { products } from './steps/09-products'
import { mcp } from './steps/10-mcp'
import { connected } from './steps/11-connected'

// README.md in this folder draws how the steps run, stop and resume.
const STEPS: Record<StepId, Step> = {
    purpose,
    login,
    project,
    'agents-md': agentsMd,
    install,
    review,
    verify,
    sources,
    products,
    mcp,
    connected,
}

const SUMMARY_EVENTS_WINDOW_MS = 24 * 60 * 60 * 1000

function isDone(run: SetupRun, id: StepId): Promise<boolean> {
    return STEPS[id].isDone?.(run) ?? Promise.resolve(completed(run, id))
}

async function doneSteps(run: SetupRun): Promise<DoneStep[]> {
    const steps = await Promise.all(
        STEP_IDS.map(async (id) => ((await isDone(run, id)) ? { step: id, summary: await STEPS[id].summary(run) } : []))
    )
    return steps.flat()
}

// The count covers the last day at most, so a folder connected long ago doesn't scan every event
// since. A failure that can't pass, such as a missing query:read, leaves the summary without a count.
// The count is optional, so a slow query can't hold up `hog setup`.
const SUMMARY_QUERY_TIMEOUT_MS = 5_000

async function recentEvents(run: SetupRun): Promise<EventsContext | undefined> {
    const { state, context } = run
    const checked = context.events !== undefined && context.events.status !== 'not_checked'
    if (!state || !context.loggedIn || checked) {
        return context.events
    }

    const events = eventsContext(Math.max(state.startedAt, run.ctx.runtime.now() - SUMMARY_EVENTS_WINDOW_MS))
    return countEvents(run, events, SUMMARY_QUERY_TIMEOUT_MS).then(
        (count) => countedEvents(events, count),
        (error: unknown) => (countFailed(error) ? failedEvents(events, error.message) : events)
    )
}

const READ_PROXY = 'hog skills read instrument-reverse-proxy'

const CONNECTED =
    'PostHog is set up in this folder. The PostHog section in `AGENTS.md` lists the commands for later PostHog work.'
const NO_EVENTS = "PostHog hasn't received any events yet. Run the app and use it, then run `hog setup` to check again."
const eventsCheckFailed = (error: string): string =>
    `hog couldn't check whether PostHog has received events: ${error} This doesn't mean no events arrived. Run \`${SETUP_COMMAND}\` to check again.`
const SUGGEST_PROXY = `If the app uses posthog-js and its \`api_host\` is still a PostHog host, also tell the user, without commands, that a reverse proxy sends PostHog's browser requests through the app's own domain, so events, feature flags, and surveys keep loading where requests to PostHog's domains are blocked, and that you can set one up. Don't set one up unless they ask: it can need a DNS change and an organization admin. If they ask, run \`${READ_PROXY}\` and follow it.`
const FOLLOW_UPS = `When the user asks for something the message offers, use \`context\`: a product's \`command\` in \`context.products\`, \`hog skills add <name...>\` with names from \`context.skills\`, \`context.mcp.command\` for the MCP server, and \`${SETUP_COMMAND}\` to check for events again.`

const CONNECT_SOURCES = `\`context.sources\` lists tools the app uses whose data PostHog can import, and the message links PostHog's pages for connecting them. On those pages the user signs in to the tool or enters its credentials, and PostHog creates the source, so prefer the links to asking for credentials, and never ask the user to paste one into the chat. To connect a source while you work with the user, run \`hog skills read instrument-data-warehouse\` and follow it: it gets a link with \`hog api call data-warehouse-source-connect-link\` and creates the source from what the user saved. Only when the user already gave you a source's credentials, or they are in the project's env files and the user agreed that you use them, may you create it with \`hog api call external-data-sources-create -\`, passing the input on stdin. Never print a credential in a message, a command or its output. Say in your summary which sources you connected.`

const SKILL_WORDS: Partial<Record<ProductId, string>> = {
    'session-replay': 'replay',
    'feature-flags': 'flag',
    experiments: 'experiment',
    surveys: 'survey',
    'error-tracking': 'error',
    'llm-analytics': 'llm',
    logs: 'log',
    'web-analytics': 'web-analytics',
    'data-warehouse': 'warehouse',
}
const MAX_OTHER_PRODUCTS = 5

// The wrap-up the agent sends as it is, so the person gets every part of it whatever the agent's style.
// A product label inside a sentence, keeping acronyms such as AI.
function inSentence(label: string): string {
    return /^[A-Z][a-z]/.test(label) ? label.charAt(0).toLowerCase() + label.slice(1) : label
}

function doneMessage(run: SetupRun, events: EventsContext | undefined): string {
    const { context, state } = run
    const chosen = state?.products ?? []
    const skills = context.skills ?? []
    const region = context.host === undefined ? '' : ` on ${context.host}`

    const withSkills = chosen.filter((id) => {
        const word = SKILL_WORDS[id]
        return word !== undefined && skills.some((skill) => skill.id.includes(word))
    })
    // The install sets up product analytics, so it isn't offered again.
    const others = (context.products ?? [])
        .filter((product) => !product.chosen && product.id !== 'product-analytics')
        .slice(0, MAX_OTHER_PRODUCTS)
    const { mcp } = context

    const offers = [
        others.length > 0
            ? `Set up ${joinList(
                  others.map((product) => inSentence(product.label)),
                  'and'
              )}`
            : '',
        withSkills.length > 0
            ? `Add PostHog skills for ${joinList(
                  withSkills.map((id) => inSentence(productLabel(id))),
                  'and'
              )}, so later sessions know how to work with them`
            : 'Add PostHog skills, so later sessions know how to work with PostHog',
        mcp?.foreign
            ? `Replace the \`posthog\` MCP server in \`${mcp.foreign.path}\`, which points at another server`
            : mcp && !mcp.configured
              ? "Connect PostHog's MCP server, so I can look at your PostHog data in later sessions"
              : '',
    ].filter(Boolean)

    const status = [
        `PostHog is set up in this app, in project ${context.projectId ?? 'unknown'}${region}.`,
        eventsMessage(events),
    ]
        .filter(Boolean)
        .join('\n')

    return [
        status,
        sourceLinks(context.sources, context.sourcesIndexUrl),
        `If you want, I can also:\n${offers.map((offer) => `- ${offer}`).join('\n')}`,
    ]
        .filter(Boolean)
        .join('\n\n')
}

function sourceLinks(sources: SourceInfo[] | undefined, indexUrl: string | undefined): string {
    if (!sources?.length) {
        return ''
    }
    const one = sources.length === 1
    const rest = sources.length - MAX_SOURCE_LINKS
    const links = sources.slice(0, MAX_SOURCE_LINKS).map((source) => `- ${source.label}: ${source.url}`)
    if (rest > 0) {
        const where = indexUrl ? 'The page above lists them.' : 'Ask me for their links.'
        links.push(`- ${rest} more, such as ${sources[MAX_SOURCE_LINKS]?.label}. ${where}`)
    }
    const intro = `PostHog can import data from ${one ? 'a tool' : 'tools'} this app uses, so you can analyze it next to your events.`
    const list = links.join('\n')
    return indexUrl
        ? `${intro} Connect ${one ? 'it' : 'them'} in ${indexUrl}\nOr open a link to connect ${one ? 'it on its own' : 'them individually'}:\n${list}`
        : `${intro} Open a link to connect ${one ? 'it' : 'one'}:\n${list}`
}

function eventsMessage(events: EventsContext | undefined): string {
    switch (events?.status) {
        case 'found':
            return `PostHog has received ${events.count} ${events.count === 1 ? 'event' : 'events'} since setup started.`
        case 'none':
            return "PostHog hasn't received any events from the app yet. Start the app and click around a few pages, then tell me and I'll check again."
        case 'failed':
            return `I couldn't check whether PostHog has received events from the app: ${events.error} Tell me when you want me to check again.`
        default:
            return ''
    }
}

// Only the call that finishes setup has the lists, and a person at a terminal sees them printed.
function finishedForAgent(run: SetupRun): boolean {
    return run.ctx.prompts === undefined && run.done.some(({ step }) => step === 'connected')
}

function doneInstructions(events: EventsContext | undefined): string {
    const eventsNote =
        events?.status === 'none' ? NO_EVENTS : events?.status === 'failed' ? eventsCheckFailed(events.error) : ''
    return [CONNECTED, eventsNote].filter(Boolean).join(' ')
}

// Once connected, `hog setup` reports the folder instead of a step.
async function connectedResult(run: SetupRun): Promise<SetupResult> {
    await run.fillLoginContext()

    const [events, done] = await Promise.all([recentEvents(run), run.done.length > 0 ? run.done : doneSteps(run)])
    const { context } = run
    context.events = events
    context.agentsMd ??= [{ path: join(run.scope.folder, AGENTS_FILE), status: 'unchanged' }]

    return {
        step: 'connected',
        status: 'connected',
        code: null,
        done,
        context,
        next: context.loggedIn
            ? finishedForAgent(run)
                ? {
                      kind: 'done',
                      instructions: [
                          'PostHog is set up. End your turn with a short summary of what you changed in the app, then send the user `next.message` as it is.',
                          FOLLOW_UPS,
                          SUGGEST_PROXY,
                          context.sources?.length ? CONNECT_SOURCES : '',
                      ]
                          .filter(Boolean)
                          .join(' '),
                      message: doneMessage(run, events),
                  }
                : { kind: 'done', instructions: doneInstructions(events) }
            : {
                  kind: 'run',
                  command: 'hog auth login',
                  instructions: "PostHog is set up in this folder, but you aren't logged in. Run `hog auth login`.",
              },
    }
}

// A clone without the state file counts as connected when its AGENTS.md has the final note and
// posthog.json names a project.
export async function cloneIsConnected(run: SetupRun): Promise<boolean> {
    const [loaded, stage] = await Promise.all([run.ctx.config(), blockStage(run.ctx.runtime, run.scope.folder)])
    const config = loaded?.config

    return config?.host !== undefined && config.projectId !== undefined && stage === 'final'
}

// `hog setup status` (next false) only describes. `hog setup` does the current step and every step
// after it that needs nobody, and stops at the first one that needs the person or the agent.
export async function runSetup(ctx: Context, input: SetupInput): Promise<SetupResult> {
    const scope = await setupScope(ctx)
    const run = new SetupRun(ctx, input, scope, await readState(ctx, scope))

    if (completed(run, 'connected') || (run.state === undefined && (await cloneIsConnected(run)))) {
        return (await addProducts(run)) ?? connectedResult(run)
    }

    for (const id of STEP_IDS) {
        if (!(await isDone(run, id))) {
            run.firstStep ??= id
            const stop = await STEPS[id].advance(run)
            if (stop) {
                return run.stopped(id, stop)
            }
        }

        run.done.push({ step: id, summary: await STEPS[id].summary(run) })
    }

    return connectedResult(run)
}
