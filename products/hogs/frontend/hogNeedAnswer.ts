import type { HogNeedApi, HogTopicStateApi } from './generated/api.schemas'

export interface HogNeedAnswer {
    message?: string
    text?: string
}

function savedAnswer(
    state: Pick<HogTopicStateApi, 'goal_findings' | 'topic' | 'removed_facts'>,
    need: HogNeedApi
): string | undefined {
    const id = need.kind === 'goal_question' ? state.goal_findings?.[need.source]?.answer_fact_id : undefined
    const fact = id ? (state.topic.facts.find((row) => row.id === id) ?? state.removed_facts?.[id]) : undefined
    return fact?.text.trim() ? fact.text : undefined
}

export function needAnswer(
    state: Pick<HogTopicStateApi, 'goal_findings' | 'topic' | 'removed_facts'>,
    need: HogNeedApi,
    shown: ReadonlySet<string>
): HogNeedAnswer | undefined {
    if (need.status !== 'resolved' || !need.resolution) {
        return undefined
    }
    const { answer_message_id: message, answer_text: typed } = need.resolution
    if (message && shown.has(message)) {
        return { message }
    }
    const text = typed?.trim() ? typed : savedAnswer(state, need)
    return text ? { text } : undefined
}
