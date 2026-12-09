import { z } from 'zod'

import { HogError } from '@/core/errors'
import { isTransient } from '@/posthog/api'
import { runHogQL } from '@/posthog/query'

import type { EventsContext } from '../result'
import { runNext, type SetupRun, type Step } from '../setup-run'
import { SETUP_COMMAND } from '../state'

// A client clock can run behind PostHog's, so events count by when PostHog received them, and the
// timestamp bound only keeps the query on recent partitions.
const CLOCK_SKEW = 'interval 1 day'

const CountSchema = z.number().or(z.string().regex(/^\d+$/).transform(Number))
const UNREADABLE_COUNT = 'events_count_unreadable'

export function eventsContext(startedAt: number): EventsContext {
    const since = new Date(startedAt).toISOString()
    const query = `select count() from events where created_at >= toDateTime('${since}') and timestamp >= toDateTime('${since}') - ${CLOCK_SKEW}`

    return { since, count: null, query, status: 'not_checked' }
}

export function countedEvents({ since, query }: EventsContext, count: number): EventsContext {
    return { since, count, query, status: count > 0 ? 'found' : 'none' }
}

export function failedEvents({ since, query }: EventsContext, error: string): EventsContext {
    return { since, count: null, query, status: 'failed', error }
}

export async function countEvents(run: SetupRun, events: EventsContext, timeoutMs?: number): Promise<number> {
    const response = await runHogQL(await run.api(), events.query, { timeoutMs, refresh: 'force_blocking' })
    const count = CountSchema.safeParse(response.results[0]?.[0])
    if (!count.success) {
        throw new HogError(UNREADABLE_COUNT, "PostHog's answer to the event count had no count in it.")
    }
    return count.data
}

export function countFailed(error: unknown): error is HogError {
    return error instanceof HogError && (isTransient(error) || error.code === UNREADABLE_COUNT)
}

// Long enough for an app that just started to send its first event, short enough that the agent
// can finish its turn. Setup goes on without events, and `hog setup` keeps counting them.
const WAIT_MS = 30_000
const POLL_MS = 5_000
const MIN_QUERY_MS = 1_000

// A later failed count keeps an earlier answer, because only an answer can say no events arrived.
async function waitForEvents(run: SetupRun, events: EventsContext): Promise<EventsContext> {
    const { runtime } = run.ctx
    const deadline = runtime.now() + WAIT_MS
    let answered: EventsContext | undefined
    let failure = ''

    for (;;) {
        const timeoutMs = Math.max(deadline - runtime.now(), MIN_QUERY_MS)
        try {
            answered = countedEvents(events, await countEvents(run, events, timeoutMs))
        } catch (error) {
            if (!countFailed(error)) {
                throw error
            }

            failure = error.message
        }

        if (answered?.status === 'found' || runtime.now() >= deadline) {
            if (answered) {
                return answered
            }

            run.context.warnings.push(`hog couldn't check for events: ${failure}`)
            return failedEvents(events, failure)
        }

        await runtime.sleep(Math.min(POLL_MS, deadline - runtime.now()))
    }
}

export const verify: Step = {
    summary: () => 'Checked for events',

    async advance(run) {
        const events = eventsContext(run.state?.startedAt ?? 0)
        if (!run.input.next) {
            run.context.events = events
            return runNext(
                'setup_verify_pending',
                `Run \`${SETUP_COMMAND}\` to wait up to 30 seconds for events PostHog received since ${events.since}.`
            )
        }

        run.context.events = await waitForEvents(run, events)
        await run.complete('verify')

        return undefined
    },
}
