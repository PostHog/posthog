import type { CallToolResult } from '@modelcontextprotocol/sdk/types.js'

import type { ShellAccess } from '../../lib/client-detection'
import { APP_DATA_META_KEY } from '../types'

export interface GetStartedCardData {
    project_id: number
    project_name: string
    has_events: boolean
    shell_access: ShellAccess
    hog_prompt: string
    github_connect_url: string | null
    snippet: string
    _posthogUrl: string
    analytics_groups: Record<string, string>
}

export type CardAction = 'copy_hog_prompt' | 'connect_github' | 'copy_snippet'

export const FIRST_EVENT_POLL_INTERVAL_MS = 10_000
export const FIRST_EVENT_POLL_LIMIT_MS = 30 * 60_000

export function cardActions(card: Pick<GetStartedCardData, 'shell_access' | 'github_connect_url'>): CardAction[] {
    const github: CardAction[] = card.github_connect_url ? ['connect_github'] : []
    return card.shell_access === 'no'
        ? [...github, 'copy_snippet', 'copy_hog_prompt']
        : ['copy_hog_prompt', ...github, 'copy_snippet']
}

export function readHasEvents(
    result: Pick<CallToolResult, 'structuredContent' | '_meta' | 'isError'>
): boolean | undefined {
    if (result.isError) {
        return undefined
    }
    const card = (result._meta?.[APP_DATA_META_KEY] ?? result.structuredContent) as { has_events?: unknown } | undefined
    return typeof card?.has_events === 'boolean' ? card.has_events : undefined
}
