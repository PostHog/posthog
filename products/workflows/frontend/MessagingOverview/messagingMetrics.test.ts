import { messageStatusLabels, noDeviceRate } from './messagingMetrics'

describe('messagingMetrics', () => {
    it.each([
        ['counts failed pushes as attempts', { push_sent: 0, push_skipped: 10, push_failed: 90 }, 0.1],
        ['has no rate without attempts', { push_sent: 0, push_skipped: 0, push_failed: 0 }, null],
    ])('noDeviceRate %s', (_, counts, rate) => {
        expect(noDeviceRate(counts)).toEqual(rate)
    })

    it.each([
        [
            'a live workflow',
            { status: 'active', paused: false, email_sending_paused: false, broadcast_state: null },
            [],
        ],
        [
            'a workflow its owner paused',
            { status: 'draft', paused: true, email_sending_paused: false, broadcast_state: null },
            ['Paused'],
        ],
        [
            'a live workflow whose email PostHog paused',
            { status: 'active', paused: true, email_sending_paused: true, broadcast_state: null },
            ['Email paused'],
        ],
        [
            'a draft workflow',
            { status: 'draft', paused: false, email_sending_paused: false, broadcast_state: null },
            ['Draft'],
        ],
        [
            'a scheduled broadcast',
            { status: 'active', paused: false, email_sending_paused: false, broadcast_state: 'scheduled' },
            ['Scheduled'],
        ],
        [
            'a partly sent broadcast whose email PostHog paused',
            { status: 'active', paused: true, email_sending_paused: true, broadcast_state: 'partially_sent' },
            ['Partly sent', 'Email paused'],
        ],
        [
            'a sent broadcast',
            { status: 'active', paused: false, email_sending_paused: false, broadcast_state: 'sent' },
            [],
        ],
    ] as const)('messageStatusLabels tags %s', (_, fields, labels) => {
        expect(messageStatusLabels(fields)).toEqual(labels)
    })
})
