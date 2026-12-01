import { CyclotronJobInvocation, CyclotronJobInvocationHogFunction } from './types'

export const READ_GUARDED_INTERNAL_EVENTS: ReadonlySet<string> = new Set(['$signals_report_ready'])

export const HIDDEN_OUTPUT_MESSAGE =
    'Output hidden. This destination handles data that needs its own read access, so its log text is not stored.'

export function hidesInvocationOutput(invocation: CyclotronJobInvocation): boolean {
    if (!('hogFunction' in invocation)) {
        return false
    }
    const eventName = (invocation as CyclotronJobInvocationHogFunction).state?.globals?.event?.event
    return typeof eventName === 'string' && READ_GUARDED_INTERNAL_EVENTS.has(eventName)
}
