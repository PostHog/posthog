import { WorkState, WorkThread, reportThreads, reviewThreads, selectedReviewThread } from './hogWorkState'

jest.mock('lib/api', () => ({}))
jest.mock('./hogsLogic', () => ({}))

it('keeps published reports, orders urgent reports first, and excludes archived or source-only threads', () => {
    const report: WorkThread = {
        id: 'weekly',
        subject: 'Weekly report',
        summary: 'Weekly findings',
        state: 'Handled',
        updated_at: '2025-01-03T00:00:00Z',
        unseen: false,
        review_version: 0,
        messages: [{ id: 'one', author: 'Weekly review', text: 'Ready', producer: { Routine: 'weekly-review' } }],
        report_sources: { references: [] },
    }
    const threads = [
        report,
        { ...report, id: 'evidence', source_material: true },
        { ...report, id: 'archived' },
        { ...report, id: 'chat', messages: [{ ...report.messages[0], producer: 'User' }] },
        { ...report, id: 'urgent', report_sources: { priority: 'P0', references: [] } },
        {
            ...report,
            id: 'scout',
            updated_at: '2025-01-01T00:00:00Z',
            messages: [{ ...report.messages[0], producer: 'System' }],
            report_sources: { external: { id: 'external' }, references: [] },
        },
    ]
    expect(
        reportThreads({ topic: { name: 'Research' }, threads, archived_threads: ['archived'] }).map((t) => t.id)
    ).toEqual(['urgent', 'weekly', 'scout'])
})

it('opens an archived review only when it is selected, never from the default list', () => {
    const base = {
        subject: 's',
        summary: 's',
        updated_at: '2026-12-01T00:00:00Z',
        unseen: false,
        review_version: 0,
        messages: [],
    }
    const state: WorkState = {
        topic: { name: 'Hog' },
        threads: [
            { ...base, id: 'archived', state: { NeedsYou: { reason: 'r', suggestions: ['Leave'] } } },
            { ...base, id: 'handled', state: 'Handled' },
        ],
        archived_threads: ['archived', 'handled'],
    }
    expect(reviewThreads(state).map((t) => t.id)).toEqual([])
    expect(['archived', 'handled', 'missing'].map((id) => selectedReviewThread(state, id)?.id ?? null)).toEqual([
        'archived',
        null,
        null,
    ])
})
