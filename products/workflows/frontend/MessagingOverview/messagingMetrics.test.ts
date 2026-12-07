import { clickRate, messageStatusLabels, noDeviceRate, openRate } from './messagingMetrics'

const NO_SENDS = { email_sent: 0, email_untracked: 0, email_opened: 0, email_clicked: 0, push_sent: 0, push_opened: 0 }

describe('messagingMetrics', () => {
    it.each([
        [
            'leaves untracked sends out',
            { email_sent: 100, email_untracked: 60, email_opened: 20, email_clicked: 4 },
            [0.5, 0.1],
        ],
        [
            'adds push sends to the open rate only',
            { email_sent: 10, email_opened: 5, email_clicked: 1, push_sent: 10, push_opened: 5 },
            [0.5, 0.1],
        ],
        ['has no rate when every send is untracked', { email_sent: 50, email_untracked: 50 }, [null, null]],
        ['has no rate when more sends are untracked than sent', { email_sent: 5, email_untracked: 9 }, [null, null]],
    ])('openRate and clickRate %s', (_, counts, rates) => {
        const merged = { ...NO_SENDS, ...counts }
        expect([openRate(merged), clickRate(merged)]).toEqual(rates)
    })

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
            'a broadcast its sender moved back to draft',
            { status: 'draft', paused: true, email_sending_paused: false, broadcast_state: 'draft' },
            ['Paused'],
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
