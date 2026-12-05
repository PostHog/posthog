import type { HogFactApi, HogPendingQuestionApiSuggestionsItem, HogTopicStateApi } from './generated/api.schemas'

export type FactReviewStatus = 'active' | 'queued'

export interface FactReview {
    key: string
    thread: string
    reason: string
    status: FactReviewStatus
    archived: boolean
    facts: string[]
    choices: FactChoice[]
}

export interface FactChoice {
    changed: string
    other: string
    resolution: string
    suggestion: HogPendingQuestionApiSuggestionsItem
}

const withdrawals = new Set(['RetireDependent', 'KeepDependent'])

function isCurrent(fact: HogFactApi | undefined): fact is HogFactApi {
    return !!fact && !fact.superseded_by && !fact.invalidated_by && !fact.withdrawn_at
}

function factChoice(suggestion: HogPendingQuestionApiSuggestionsItem): FactChoice | null {
    const resolve = typeof suggestion === 'object' ? suggestion.ResolveFacts : undefined
    return resolve ? { ...resolve, suggestion } : null
}

function seenRemoval(context: HogTopicStateApi, id: string): boolean {
    return context.history.some(({ kind }) => typeof kind === 'object' && kind.FactRemoved === id)
}

function resolvable(context: HogTopicStateApi, facts: Map<string, HogFactApi>, choice: FactChoice): boolean {
    const { changed, other, resolution } = choice
    if (changed === other || !isCurrent(facts.get(other))) {
        return false
    }
    if (withdrawals.has(resolution)) {
        return !isCurrent(facts.get(changed)) && (facts.has(changed) || seenRemoval(context, changed))
    }
    return isCurrent(facts.get(changed))
}

export function factReviews(context: HogTopicStateApi): FactReview[] {
    const facts = new Map(context.topic.facts.map((fact) => [fact.id, fact]))
    const archived = new Set(context.archived_threads)
    const reviews: FactReview[] = []
    for (const thread of context.threads) {
        const active = typeof thread.state === 'object' ? thread.state.NeedsYou : undefined
        const questions = [
            ...(active ? [{ reason: active.reason, suggestions: active.suggestions, queued: false }] : []),
            ...(thread.pending_questions ?? []).map((question) => ({ ...question, queued: true })),
        ]
        questions.forEach((question, index) => {
            const choices = question.suggestions
                .map(factChoice)
                .filter((choice): choice is FactChoice => !!choice && resolvable(context, facts, choice))
            const ids = [...new Set(choices.flatMap((choice) => [choice.changed, choice.other]))].filter((id) =>
                isCurrent(facts.get(id))
            )
            if (!ids.length) {
                return
            }
            reviews.push({
                key: `${thread.id}:${index}`,
                thread: thread.id,
                reason: question.reason,
                status: question.queued ? 'queued' : 'active',
                archived: archived.has(thread.id),
                facts: ids,
                choices,
            })
        })
    }
    const rank = (review: FactReview): number => (review.status === 'queued' ? 1 : 0) + (review.archived ? 2 : 0)
    return reviews.sort((a, b) => rank(a) - rank(b))
}
