import { type ExperimentData, getConclusion, getStatus } from './utils'

const base: ExperimentData = { id: 1, name: 'Experiment' }
const started = { start_date: '2026-10-01T10:00:00Z' }
const ended = { ...started, end_date: '2026-10-20T10:00:00Z' }

describe('experiment labels', () => {
    test.each<[string, Partial<ExperimentData>, ReturnType<typeof getStatus>]>([
        ['draft', { status: 'draft' }, { label: 'Draft', variant: 'default' }],
        ['running', { ...ended, status: 'running' }, { label: 'Running', variant: 'success' }],
        ['paused', { ...started, status: 'paused' }, { label: 'Paused', variant: 'warning' }],
        ['exposure_frozen', { ...started, status: 'exposure_frozen' }, { label: 'Exposure frozen', variant: 'info' }],
        ['stopped', { ...started, status: 'stopped' }, { label: 'Complete', variant: 'completed' }],
        ['missing, not started', {}, { label: 'Draft', variant: 'default' }],
        ['null, started', { ...started, status: null }, { label: 'Running', variant: 'success' }],
        ['unknown, ended', { ...ended, status: 'some_new_state' }, { label: 'Complete', variant: 'completed' }],
        ['archived', { ...started, status: 'paused', archived: true }, { label: 'Paused', variant: 'warning' }],
    ])('status %s', (_, fields, expected) => {
        expect(getStatus({ ...base, ...fields })).toEqual(expected)
    })

    test.each<[string, ReturnType<typeof getConclusion>]>([
        ['won', { label: 'Won', variant: 'success' }],
        ['lost', { label: 'Lost', variant: 'destructive' }],
        ['inconclusive', { label: 'Inconclusive', variant: 'warning' }],
        ['stopped_early', { label: 'Stopped early', variant: 'default' }],
        ['invalid', { label: 'Invalid', variant: 'default' }],
        ['needs_more_data', { label: 'Needs more data', variant: 'default' }],
    ])('conclusion %s', (conclusion, expected) => {
        expect(getConclusion({ ...base, conclusion })).toEqual(expected)
    })
})
