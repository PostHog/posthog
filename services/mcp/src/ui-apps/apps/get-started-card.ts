import type { ShellAccess } from '../../lib/client-detection'

export const GET_STARTED_TOOL_NAME = 'get-started'

export interface GetStartedCardData {
    project_id: number
    project_name: string
    has_events: boolean
    issued_at: string
    shell_access: ShellAccess
    hog_prompt: string
    github_connect_url: string | null
    snippet: string
    _posthogUrl: string
    analytics_groups: Record<string, string>
}

export type CardAction = 'copy_hog_prompt' | 'connect_github' | 'copy_snippet'

export type CheckStopReason = 'time_limit' | 'unsupported' | 'errors' | 'other_project'

export type CheckStep =
    | { state: 'received' }
    | { state: 'stopped'; reason: CheckStopReason }
    | { state: 'checking'; failures: number }

export type CheckAnswer = { card: Pick<GetStartedCardData, 'project_id' | 'has_events'> | null; isError?: boolean }

export const FIRST_EVENT_CHECK_INTERVAL_MS = 60_000
export const FIRST_EVENT_CHECK_LIMIT_MS = 30 * 60_000
const MAX_FAILED_CHECKS = 3

export function cardActions(card: Pick<GetStartedCardData, 'shell_access' | 'github_connect_url'>): CardAction[] {
    const github: CardAction[] = card.github_connect_url ? ['connect_github'] : []
    return card.shell_access === 'no'
        ? [...github, 'copy_snippet', 'copy_hog_prompt']
        : ['copy_hog_prompt', ...github, 'copy_snippet']
}

// The window runs from when the server built the card, so a card that a reopened chat shows again stays quiet.
export function checksFirstEvent(card: Pick<GetStartedCardData, 'has_events' | 'issued_at'>, now: number): boolean {
    return !card.has_events && now < Date.parse(card.issued_at) + FIRST_EVENT_CHECK_LIMIT_MS
}

// Only a failed first call shows that the host cannot call tools from an app. A later failure can pass on its own.
export function checkStep(
    answer: CheckAnswer | 'failed',
    { answered, failures, projectId }: { answered: boolean; failures: number; projectId: number }
): CheckStep {
    if (answer === 'failed' && !answered) {
        return { state: 'stopped', reason: 'unsupported' }
    }
    if (answer !== 'failed' && !answer.isError && typeof answer.card?.has_events === 'boolean') {
        if (answer.card.project_id !== projectId) {
            return { state: 'stopped', reason: 'other_project' }
        }
        return answer.card.has_events ? { state: 'received' } : { state: 'checking', failures: 0 }
    }
    return failures + 1 >= MAX_FAILED_CHECKS
        ? { state: 'stopped', reason: 'errors' }
        : { state: 'checking', failures: failures + 1 }
}
