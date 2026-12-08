import type { HogNeedApi, HogNeedClosureApi } from './generated/api.schemas'
import { isPostHogAccessNeed } from './hogPermissionValues'

const KIND_LABELS: Record<string, string> = {
    approval: 'Approval',
    proposal: 'Proposal',
    change_live: 'Proposal',
    change_retry: 'Proposal',
    question: 'Question',
    goal_question: 'Question',
    connector: 'Connection',
    repository: 'Connection',
    inbox: 'Review',
    review: 'Review',
    model: 'Retry',
    retry: 'Retry',
    goal_check: 'Check',
    rhythm: 'Suggestion',
    scout: 'Research',
    budget: 'Budget',
}

export function needKindLabel(need: HogNeedApi): string {
    return isPostHogAccessNeed(need) ? 'Access request' : (KIND_LABELS[need.kind] ?? 'Request')
}

const CLOSURE_LABELS: Record<HogNeedClosureApi['state'], string | undefined> = {
    answered: undefined,
    covered: 'Covered',
    withdrawn: 'Withdrawn',
    closed: 'Closed',
}

export function closureLabel(closure: HogNeedClosureApi | undefined): string | undefined {
    return closure ? CLOSURE_LABELS[closure.state] : undefined
}
