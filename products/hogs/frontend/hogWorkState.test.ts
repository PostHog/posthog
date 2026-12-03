import { WorkThread, reportThreads } from './hogWorkState'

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
