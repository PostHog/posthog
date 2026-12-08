import type {
    HogFactApi,
    HogMessageApi,
    HogSnapshotApi,
    HogTaskApi,
    HogThreadApi,
    HogTopicApi,
    HogTopicStateApi,
} from './generated/api.schemas'

const AT = '2026-12-01T00:00:00Z'

export function hogMessage(id: string, extra: Partial<HogMessageApi> = {}): HogMessageApi {
    return { id, producer: 'User', origin: null, author: 'You', at: AT, text: id, ...extra }
}

export function hogThread(id: string, extra: Partial<HogThreadApi> = {}): HogThreadApi {
    return {
        id,
        key: '',
        subject: id,
        summary: id,
        state: 'Handled',
        review_version: 0,
        messages: [],
        outcomes: [],
        unseen: false,
        created_at: AT,
        updated_at: AT,
        ...extra,
    }
}

export function hogTask(id: string, extra: Partial<HogTaskApi> = {}): HogTaskApi {
    return {
        id,
        title: id,
        column: 'Todo',
        added_by: 'User',
        from_thread: null,
        queued: false,
        review_before_start: false,
        review_version: 0,
        worker: null,
        action: null,
        result: null,
        draft: null,
        log: [],
        created_at: AT,
        updated_at: AT,
        ...extra,
    }
}

export function hogFact(id: string, extra: Partial<HogFactApi> = {}): HogFactApi {
    return {
        id,
        text: id,
        provenance: { author: 'Topic agent', via: 'topic chat', at: AT },
        superseded_by: null,
        ...extra,
    }
}

export function hogState(
    extra: Partial<Omit<HogTopicStateApi, 'topic'>> & { topic?: Partial<HogTopicApi> } = {}
): HogTopicStateApi {
    const { topic, ...rest } = extra
    return {
        topic: {
            id: 'hog',
            name: 'Hog',
            mission: '',
            created_at: AT,
            goals: [],
            facts: [],
            rules: [],
            routines: [],
            context_sources: [],
            budget: { weekly_usd: null },
            posthog_changes: 'ask_first',

            ...topic,
        },
        permissions: [],
        archived: false,
        deleted: false,
        archived_threads: [],
        deleted_files: {},
        removed_facts: {},
        removed_rules: {},
        threads: [],
        open_requests: [],
        tasks: [],
        activity: [],
        history: [],
        goal_findings: {},
        goal_proposals: {},
        goal_scout_runs: {},
        pending_goal_research: [],
        ...rest,
    }
}

export function hogSnapshot(
    state: HogTopicStateApi,
    extra: Partial<Omit<HogSnapshotApi, 'state'>> = {}
): HogSnapshotApi {
    return { revision: 1, state, live: { threads: [], tasks: [] }, first_unseen: null, ...extra }
}
