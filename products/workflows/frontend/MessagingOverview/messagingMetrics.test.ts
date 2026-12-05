import { messageStatusLabel, noDeviceRate } from './messagingMetrics'

describe('messagingMetrics', () => {
    it.each([
        ['counts failed pushes as attempts', { push_sent: 0, push_skipped: 10, push_failed: 90 }, 0.1],
        ['has no rate without attempts', { push_sent: 0, push_skipped: 0, push_failed: 0 }, null],
    ])('noDeviceRate %s', (_, counts, rate) => {
        expect(noDeviceRate(counts)).toEqual(rate)
    })

    it.each([
        ['a live workflow', { status: 'active' as const, paused: false, broadcast_state: null }, null],
        ['a paused workflow', { status: 'active' as const, paused: true, broadcast_state: null }, 'Paused'],
        ['a draft workflow', { status: 'draft' as const, paused: false, broadcast_state: null }, 'Draft'],
        [
            'a scheduled broadcast',
            { status: 'active' as const, paused: false, broadcast_state: 'scheduled' as const },
            'Scheduled',
        ],
        ['a sent broadcast', { status: 'active' as const, paused: false, broadcast_state: 'sent' as const }, null],
    ])('messageStatusLabel tags %s', (_, fields, label) => {
        expect(messageStatusLabel(fields)).toEqual(label)
    })
})
