import type { ToolTraceCallsApi } from '../../generated/api.schemas'
import { toolTraceMoment } from './toolTraceMoment'

const CALLS: ToolTraceCallsApi = {
    traceId: 'trace-1',
    calls: 3,
    lastCallAt: '2026-09-07T10:00:00Z',
    failures: 1,
    lastFailureAt: '2026-09-07T10:05:00Z',
}

describe('toolTraceMoment', () => {
    it.each<[string, ToolTraceCallsApi, 'calls' | 'failures', ReturnType<typeof toolTraceMoment>]>([
        ['the latest of several calls', CALLS, 'calls', { at: '2026-09-07T10:00:00Z', countLabel: '3 calls' }],
        ['a single failure, with no count', CALLS, 'failures', { at: '2026-09-07T10:05:00Z', countLabel: null }],
        ['no call in the range', { ...CALLS, calls: 0, lastCallAt: null }, 'calls', null],
    ])('shows %s', (_name, calls, section, expected) => {
        expect(toolTraceMoment(calls, section)).toEqual(expected)
    })
})
