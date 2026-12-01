import { Dayjs, dayjs } from 'lib/dayjs'
import { humanFriendlyNumber } from 'lib/utils/numbers'

const STILL_SENDING_WINDOW_DAYS = 7

export const RUN_AUDIENCE_METRICS = [
    'triggered',
    'succeeded',
    'failed',
    'canceled',
    'email_sent',
    'email_opted_out',
    'email_suppressed',
    'email_missing_recipient',
    'email_bounce_prevented',
    'message_frequency_cap_held',
    'message_frequency_cap_hold_ended',
    'message_frequency_capped',
    'filtered',
    'early_exit',
]

export function canStillBeSending(lastActivityAt: string, now: Dayjs = dayjs()): boolean {
    return now.diff(dayjs(lastActivityAt), 'day', true) <= STILL_SENDING_WINDOW_DAYS
}

export interface RunAudience {
    audience: number
    sent: number
    waitingOnCap: number
    stillToSend: number
    notSent: number
    optedOut: number
    suppressed: number
    skippedAtCap: number
    noEmail: number
    failed: number
    filteredOut: number
    exitedEarly: number
    stillSending: boolean
}

export function getRunAudience(
    totals: Record<string, number> | null | undefined,
    lastActivityAt: string,
    now: Dayjs = dayjs()
): RunAudience | null {
    if (!totals || !(totals.triggered > 0)) {
        return null
    }
    const count = (metric: string): number => totals[metric] ?? 0
    const audience = count('triggered')
    const finished = count('run_succeeded') + count('run_failed') + count('run_canceled') + count('canceled')
    const sent = count('email_sent')
    const optedOut = count('email_opted_out')
    const suppressed = count('email_suppressed')
    const skippedAtCap = count('message_frequency_capped')
    const noEmail = count('email_missing_recipient') + count('email_bounce_prevented')
    const failed = count('failed')
    const filteredOut = count('filtered')
    const exitedEarly = count('early_exit')
    const listed = sent + optedOut + suppressed + skippedAtCap + noEmail + failed + filteredOut + exitedEarly
    const unfinished = Math.max(audience - finished, 0)
    const withinWindow = canStillBeSending(lastActivityAt, now)
    const stillHeld = Math.max(count('message_frequency_cap_held') - count('message_frequency_cap_hold_ended'), 0)
    const waitingOnCap = withinWindow ? Math.min(unfinished, stillHeld) : 0
    const stillToSend = withinWindow ? unfinished - waitingOnCap : 0
    const notSent = Math.max(finished - listed, 0) + (withinWindow ? 0 : unfinished)

    return {
        audience,
        sent,
        waitingOnCap,
        stillToSend,
        notSent,
        optedOut,
        suppressed,
        skippedAtCap,
        noEmail,
        failed,
        filteredOut,
        exitedEarly,
        stillSending: withinWindow && unfinished > 0,
    }
}

export function describeRunAudience(run: RunAudience): string {
    const parts: [number, string][] = [
        [run.sent, 'sent'],
        [run.waitingOnCap, 'waiting on the frequency cap'],
        [run.stillToSend, 'still to send'],
        [run.notSent, 'not sent'],
        [run.optedOut, 'opted out'],
        [run.suppressed, 'on the suppression list'],
        [run.skippedAtCap, 'skipped by the frequency cap'],
        [run.noEmail, 'with no usable email address'],
        [run.filteredOut, "skipped by the email step's filters"],
        [run.exitedEarly, 'left early because of the exit condition'],
        [run.failed, 'failed'],
    ]
    const shown = parts.filter(([count]) => count > 0).map(([count, label]) => `${humanFriendlyNumber(count)} ${label}`)
    return `${humanFriendlyNumber(run.audience)} in audience: ${shown.join(', ') || 'nothing sent yet'}`
}
