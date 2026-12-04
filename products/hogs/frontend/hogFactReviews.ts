import type { Fact, HogContext } from './hogSections'
import { type Variant, variantName } from './hogWorkState'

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
    suggestion: Variant
}

const withdrawals = new Set(['RetireDependent', 'KeepDependent'])

function isCurrent(fact: Fact | undefined): fact is Fact {
    return !!fact && !fact.superseded_by && !fact.invalidated_by && !fact.withdrawn_at
}

function factChoice(suggestion: Variant): FactChoice | null {
    if (variantName(suggestion) !== 'ResolveFacts' || typeof suggestion !== 'object') {
        return null
    }
    const { changed, other, resolution } = (suggestion.ResolveFacts ?? {}) as Record<string, unknown>
    if (typeof changed !== 'string' || typeof other !== 'string' || typeof resolution !== 'string') {
        return null
    }
    return { changed, other, resolution, suggestion }
}

function seenRemoval(context: HogContext, id: string): boolean {
    return (context.history ?? []).some(({ kind }) => {
        const entries = kind && typeof kind === 'object' ? Object.entries(kind) : []
        return entries.length === 1 && entries[0][0] === 'FactRemoved' && entries[0][1] === id
    })
}

function resolvable(context: HogContext, facts: Map<string, Fact>, choice: FactChoice): boolean {
    const { changed, other, resolution } = choice
    if (changed === other || !isCurrent(facts.get(other))) {
        return false
    }
    if (withdrawals.has(resolution)) {
        return !isCurrent(facts.get(changed)) && (facts.has(changed) || seenRemoval(context, changed))
    }
    return isCurrent(facts.get(changed))
}

export function factReviews(context: HogContext): FactReview[] {
    const facts = new Map((context.topic.facts ?? []).map((fact) => [fact.id, fact]))
    const archived = new Set(context.archived_threads ?? [])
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
