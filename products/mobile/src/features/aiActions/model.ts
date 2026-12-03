import type { ReportTaskActionApi, ReportTaskActionRequest } from '@/api/reports'

export type PullRequestActionKind = 'get_it_merged' | 'make_it_green' | 'resolve_conflicts'
export type ReportAiActionKind = PullRequestActionKind | 'suggested_prompt'

export interface ReportAiAction {
    /** Unique in one list: the kind, and the prompt position for a suggested prompt. */
    key: string
    kind: ReportAiActionKind
    label: string
    /** The request the run gets as its first message. */
    text: string
    suggestedPromptIndex?: number
}

export const MAX_SUGGESTED_PROMPTS = 3

const PULL_REQUEST_LABELS: Record<PullRequestActionKind, string> = {
    get_it_merged: 'Get it merged',
    make_it_green: 'Make it green',
    resolve_conflicts: 'Resolve conflicts',
}

export function isPullRequestAction(kind: ReportAiActionKind): kind is PullRequestActionKind {
    return kind !== 'suggested_prompt'
}

// `implement` is the hand-off button and `ask` is the Chat button, so the row shows neither. An unavailable
// action is left out: its reason mostly says that the report has nothing for it to do.
export function reportAiActions(results: readonly ReportTaskActionApi[]): ReportAiAction[] {
    const actions: ReportAiAction[] = []
    let prompts = 0
    for (const item of results) {
        if (!item.available) {
            continue
        }
        if (item.action === 'get_it_merged' || item.action === 'make_it_green' || item.action === 'resolve_conflicts') {
            actions.push({
                key: item.action,
                kind: item.action,
                label: PULL_REQUEST_LABELS[item.action],
                text: item.text,
            })
            continue
        }
        const text = item.text.trim()
        if (
            item.action === 'suggested_prompt' &&
            item.suggested_prompt_index != null &&
            text &&
            prompts < MAX_SUGGESTED_PROMPTS
        ) {
            prompts += 1
            actions.push({
                key: `suggested_prompt:${item.suggested_prompt_index}`,
                kind: 'suggested_prompt',
                label: text,
                text,
                suggestedPromptIndex: item.suggested_prompt_index,
            })
        }
    }
    return actions
}

export function reportActionRequest(action: ReportAiAction, message: string): ReportTaskActionRequest {
    const text = message.trim()
    if (action.kind === 'suggested_prompt') {
        return text === action.text
            ? { action: 'suggested_prompt', suggested_prompt_index: action.suggestedPromptIndex }
            : { action: 'ask', message: text }
    }
    return text === action.text ? { action: action.kind } : { action: action.kind, message: text }
}
