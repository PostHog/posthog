import { type CustomerSurfaceInput, isCustomerFacingSurface } from '@/lib/event-source'
import type { FlagValue } from '@/lib/posthog/flags'

export const INBOX_LIST_TOOL = 'inbox-reports-list'

export interface InboxNudgeInput {
    flag: FlagValue
    tools: readonly { name: string }[]
    /** Read only once the flag and the tools allow the line, so a caller needs no client details before that. */
    surface: () => CustomerSurfaceInput
}

/** Whether the line could show: the flag holds the person, the list tool is advertised, and a person uses the agent.
 *  An experiment's control counts too, so both arms cover the same people. */
export function isInboxNudgeEligible({ flag, tools, surface }: InboxNudgeInput): boolean {
    if (flag !== true && typeof flag !== 'string') {
        return false
    }
    return tools.some((tool) => tool.name === INBOX_LIST_TOOL) && isCustomerFacingSurface(surface())
}

/** Whether the line shows. An inbox known to hold no reports gets none, because the line would send the agent nowhere. */
export function isInboxNudgeShown(input: InboxNudgeInput, waitingCount: number | undefined): boolean {
    // `true` is the flag without variants, and `test` is the arm of an experiment that shows the line. `control`, like any other variant, shows nothing.
    return (input.flag === true || input.flag === 'test') && waitingCount !== 0 && isInboxNudgeEligible(input)
}
