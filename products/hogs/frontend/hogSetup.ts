import type {
    HogSetupCountsApi,
    HogSetupSelectionsApi,
    HogThreadApi,
    HogThreadApiState,
    HogTopicStateApi,
} from './generated/api.schemas'

type NeedsYou = NonNullable<Exclude<HogThreadApiState, string>['NeedsYou']>
type Suggestion = Exclude<NeedsYou['suggestions'][number], string>

export type SetupProposal = NonNullable<Suggestion['Setup']>
export type SetupGroup = keyof HogSetupSelectionsApi

export const SETUP_GROUPS: SetupGroup[] = ['goals', 'sources', 'facts', 'scouts']

const APPROVED = 'Setup approved.'
const DISMISSED = 'Setup dismissed.'

export interface SetupCounts {
    goals: number
    sources: number
    facts: number
    scouts?: number
}

export interface SetupResult {
    approved: boolean
    added: SetupCounts
    present: HogSetupCountsApi | null
}

export function setupProposal(thread: HogThreadApi): SetupProposal | null {
    if (typeof thread.state !== 'object' || !thread.state.NeedsYou) {
        return null
    }
    for (const suggestion of thread.state.NeedsYou.suggestions) {
        if (typeof suggestion === 'object' && suggestion.Setup) {
            return suggestion.Setup
        }
    }
    return null
}

export function setupMessageId(thread: HogThreadApi): string {
    let last = -1
    thread.outcomes.forEach((outcome, index) => {
        if (typeof outcome === 'object' && outcome.Reply?.to === 'User') {
            last = index
        }
    })
    return last === -1 ? thread.id : `${thread.id}-reply-${last}`
}

export function setupResult(state: HogTopicStateApi, thread: HogThreadApi): SetupResult | null {
    if (thread.setup_applied) {
        return {
            approved: true,
            added: thread.setup_applied.applied,
            present: thread.setup_applied.already_present,
        }
    }
    const closing = state.activity.findLast(
        (entry) =>
            typeof entry.subject === 'object' &&
            entry.subject.Thread === thread.id &&
            (entry.text === APPROVED || entry.text === DISMISSED)
    )
    if (!closing) {
        return null
    }
    const changes = state.history.filter((change) => change.at === closing.at && typeof change.kind === 'object')
    const count = (kind: 'GoalAdded' | 'TopicUpdated' | 'FactAdded'): number =>
        changes.filter((change) => typeof change.kind === 'object' && change.kind[kind] !== undefined).length
    return {
        approved: closing.text === APPROVED,
        added: { goals: count('GoalAdded'), sources: count('TopicUpdated'), facts: count('FactAdded') },
        present: null,
    }
}

export interface SetupEntry {
    thread: HogThreadApi
    proposal: SetupProposal | null
    result: SetupResult | null
}

export function setupEntries(state: HogTopicStateApi): Map<string, SetupEntry> {
    const entries = new Map<string, SetupEntry>()
    for (const thread of state.threads) {
        const proposal = setupProposal(thread)
        const result = proposal ? null : setupResult(state, thread)
        if (proposal || result) {
            entries.set(setupMessageId(thread), { thread, proposal, result })
        }
    }
    return entries
}

function counted(count: number, one: string, many: string): string {
    return `${count} ${count === 1 ? one : many}`
}

export function listJoin(parts: string[]): string {
    return parts.length < 2 ? (parts[0] ?? '') : `${parts.slice(0, -1).join(', ')} and ${parts.at(-1)}`
}

export function setupSummary(counts: SetupCounts): string {
    const parts = [
        counts.goals ? counted(counts.goals, 'goal', 'goals') : '',
        counts.sources ? counted(counts.sources, 'source', 'sources') : '',
        counts.facts ? counted(counts.facts, 'fact', 'facts') : '',
        counts.scouts ? counted(counts.scouts, 'scout', 'scouts') : '',
    ].filter(Boolean)
    return listJoin(parts)
}

export function proposalSummary(proposal: SetupProposal): string {
    return setupSummary({
        goals: proposal.goals.length,
        sources: proposal.sources.length,
        facts: proposal.facts.length,
        scouts: proposal.scouts.length,
    })
}

export function allSelected(proposal: SetupProposal): HogSetupSelectionsApi {
    return {
        goals: proposal.goals.map((_, index) => index),
        sources: proposal.sources.map((_, index) => index),
        facts: proposal.facts.map((_, index) => index),
        scouts: proposal.scouts.map((_, index) => index),
    }
}

const ALREADY: Record<SetupGroup, [string, string, string]> = {
    goals: ['goal', 'goals', 'set'],
    sources: ['source', 'sources', 'linked'],
    facts: ['fact', 'facts', 'known'],
    scouts: ['scout', 'scouts', 'set up'],
}

function alreadyText(present: HogSetupCountsApi | null): string {
    if (!present) {
        return ''
    }
    return SETUP_GROUPS.filter((group) => present[group] > 0)
        .map((group) => {
            const [one, many, done] = ALREADY[group]
            const count = present[group]
            return `${counted(count, one, many)} ${count === 1 ? 'was' : 'were'} already ${done}.`
        })
        .join(' ')
}

export function setupDoneText(result: SetupResult | null): string {
    if (!result?.approved) {
        return 'Setup dismissed. Nothing was added.'
    }
    const added = setupSummary(result.added)
    const approved = added ? `Setup approved. Added ${added}.` : 'Setup approved. Nothing was added.'
    return [approved, alreadyText(result.present)].filter(Boolean).join(' ')
}
