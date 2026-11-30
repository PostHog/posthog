import { type CustomerSurfaceInput, isCustomerFacingSurface } from '@/lib/event-source'
import type { FlagValue } from '@/lib/posthog/flags'

export const INBOX_LIST_TOOL = 'inbox-reports-list'

export interface InboxNudgeInput {
    flag: FlagValue
    tools: readonly { name: string }[]
    /** Read only once the flag and the tools allow the line, so a caller needs no client details before that. */
    surface: () => CustomerSurfaceInput
}

export function isInboxNudgeShown({ flag, tools, surface }: InboxNudgeInput): boolean {
    // `true` is the flag without variants, and `test` is the arm of an experiment that shows the line. `control`, like any other variant, shows nothing.
    if (flag !== true && flag !== 'test') {
        return false
    }
    return tools.some((tool) => tool.name === INBOX_LIST_TOOL) && isCustomerFacingSurface(surface())
}
