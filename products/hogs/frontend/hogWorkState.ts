import type {
    HogNeedApi,
    HogScoutReportApi,
    HogTaskApi,
    HogTaskColumnEnumApi,
    HogThreadApi,
    HogTopicStateApi,
} from './generated/api.schemas'

export const columns: Record<HogTaskColumnEnumApi, string> = {
    Todo: 'To do',
    InProgress: 'In progress',
    NeedsYou: 'Needs you',
    Done: 'Done',
}
export type Variant = string | Record<string, unknown> | null
export function variantName(value?: Variant): string {
    return typeof value === 'string' ? value : (Object.keys(value ?? {})[0] ?? '')
}
export function visibleTask(task: HogTaskApi): boolean {
    return task.assignment !== 'ChatAnswer' && !(variantName(task.added_by) === 'Routine' && !task.assignment)
}
const attentionKinds = [
    'Failed runs',
    'Questions',
    'Approvals',
    'Waiting for budget',
    'Stopped runs',
    'Assigned to you',
] as const
type NeedsKind = (typeof attentionKinds)[number]

export type HeldOutcome = 'failed' | 'stopped' | 'waiting'

type HeldTask = Pick<HogTaskApi, 'id' | 'column' | 'result' | 'input_question' | 'action' | 'budget_blocked'>
type TaskHistory = Pick<HogTopicStateApi, 'activity' | 'history'>

type HistoryKind = HogTopicStateApi['history'][number]['kind']

function taskMove(kind: HistoryKind): { task: string; from: string; to: string } | undefined {
    return typeof kind === 'object' ? kind.TaskMoved : undefined
}

function movedTo(kind: HistoryKind, task: string, column: HogTaskColumnEnumApi): boolean {
    const moved = taskMove(kind)
    return moved?.task === task && moved.to === column
}

function lastTaskEntry(state: TaskHistory, task: HeldTask): HogTopicStateApi['activity'][number] | undefined {
    return state.activity.findLast((event) => typeof event.subject === 'object' && event.subject?.Task === task.id)
}

export function stoppedToTodo(state: TaskHistory, task: HeldTask): boolean {
    const entry = lastTaskEntry(state, task)
    if (task.column !== 'Todo' || entry?.actor !== 'User') {
        return false
    }
    return state.history.some((h) => {
        const moved = taskMove(h.kind)
        return h.at === entry.at && moved?.task === task.id && moved.from === 'InProgress' && moved.to === 'Todo'
    })
}

export function movedByPerson(state: TaskHistory, task: HeldTask): boolean {
    const entry = lastTaskEntry(state, task)
    if (task.column !== 'NeedsYou' || entry?.actor !== 'User' || entry.text === task.result) {
        return false
    }
    return state.history.some((h) => {
        const moved = taskMove(h.kind)
        return h.at === entry.at && moved?.task === task.id && moved.to === 'NeedsYou' && moved.from !== 'NeedsYou'
    })
}

export function needTitle(
    state: Pick<HogTopicStateApi, 'goal_proposals'>,
    need: HogNeedApi,
    fallback?: string
): string {
    if (need.kind === 'proposal') {
        return state.goal_proposals?.[need.source]?.step || fallback || need.question
    }
    return need.question.split('\n', 1)[0]
}

export function needContext(state: Pick<HogTopicStateApi, 'goal_proposals'>, need: HogNeedApi): string {
    const proposal = state.goal_proposals?.[need.source]
    if (need.kind === 'proposal') {
        return proposal?.gap_label ?? ''
    }
    return ['change_live', 'change_retry'].includes(need.kind) ? (proposal?.step ?? '') : ''
}

export function heldOutcome(state: TaskHistory, task: HeldTask): HeldOutcome {
    if (task.column !== 'NeedsYou' || !task.result || task.input_question || task.action || task.budget_blocked) {
        return 'waiting'
    }
    const entry = lastTaskEntry(state, task)
    const heldByRun =
        entry?.text === task.result &&
        state.history.some((h) => h.at === entry.at && movedTo(h.kind, task.id, 'NeedsYou'))
    if (!heldByRun) {
        return 'waiting'
    }
    return entry.actor === 'Agent' ? 'failed' : entry.actor === 'User' ? 'stopped' : 'waiting'
}

export function groupedReviews(state: HogTopicStateApi): { kind: NeedsKind; title: string; tasks: HogTaskApi[] }[] {
    const groups = new Map<string, { kind: NeedsKind; title: string; tasks: HogTaskApi[] }>()
    for (const task of state.tasks
        .filter((t) => t.column === 'NeedsYou' && (t.assignment !== 'ChatAnswer' || !!t.action))
        .sort((a, b) => b.updated_at.localeCompare(a.updated_at))) {
        const outcome = task.assignment !== 'Human' && !task.review_before_start ? heldOutcome(state, task) : 'waiting'
        const kind = task.input_question
            ? 'Questions'
            : task.action || task.review_before_start
              ? 'Approvals'
              : task.budget_blocked
                ? 'Waiting for budget'
                : outcome === 'failed'
                  ? 'Failed runs'
                  : outcome === 'stopped'
                    ? 'Stopped runs'
                    : 'Assigned to you'
        const title = task.assignment === 'ChatAnswer' ? task.action?.label || task.title : task.title
        const key = kind + '-' + title.trim().toLowerCase()
        const group = groups.get(key)
        if (group) {
            group.tasks.push(task)
        } else {
            groups.set(key, { kind, title, tasks: [task] })
        }
    }
    return [...groups.values()].sort((a, b) => attentionKinds.indexOf(a.kind) - attentionKinds.indexOf(b.kind))
}

export function openTaskQuestions(state: HogTopicStateApi): ReturnType<typeof groupedReviews> {
    return groupedReviews(state).filter(({ kind }) => kind === 'Questions' || kind === 'Approvals')
}

export function reviewThreads(state: HogTopicStateApi): HogThreadApi[] {
    return state.threads.filter(
        (thread) => thread.need?.status === 'open' && !state.archived_threads.includes(thread.id)
    )
}

export function selectedReviewThread(state: HogTopicStateApi, id: string | null | undefined): HogThreadApi | undefined {
    return state.threads.find(
        (thread) => thread.id === id && typeof thread.state === 'object' && !!thread.state.NeedsYou
    )
}

export function unopenedScoutReports(state: HogTopicStateApi): HogScoutReportApi[] {
    const filed = new Set(state.threads.map((thread) => thread.report_sources?.external?.id))
    return (state.scouts ?? []).flatMap((scout) => scout.reports).filter((report) => !filed.has(report.id))
}

export function reportThreads(state: HogTopicStateApi): HogThreadApi[] {
    return state.threads
        .filter((thread) => {
            if (!thread.report_sources || state.archived_threads.includes(thread.id)) {
                return false
            }
            const producer = variantName(thread.messages[0]?.producer)
            return (
                ['Routine', 'PostHogTask'].includes(producer) ||
                (producer === 'System' && !!thread.report_sources.external)
            )
        })
        .sort(
            (a, b) =>
                (a.report_sources?.priority ?? 'P2').localeCompare(b.report_sources?.priority ?? 'P2') ||
                b.updated_at.localeCompare(a.updated_at)
        )
}
