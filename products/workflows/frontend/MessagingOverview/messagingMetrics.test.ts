import {
    clickRate,
    messageEditorHref,
    messageStatusLabels,
    noDeviceRate,
    openRate,
    perSendSeries,
    workflowTrigger,
} from './messagingMetrics'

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
        ['a template id links to the template', '0193a1b2-0000-7000-8000-000000000001', 'templates/0193a1b2'],
        ['a template id with path segments falls back to the workflow', '../settings', '/workflows/'],
    ])('messageEditorHref: %s', (_, templateId, linkPart) => {
        const href = messageEditorHref({
            kind: 'transactional',
            is_code_send: false,
            code_email_id: null,
            template_id: templateId,
            workflow_id: '0193a1b2-0000-7000-8000-0000000000ff',
        })

        expect([href.includes(linkPart), href.includes('settings')]).toEqual([true, false])
    })

    it.each([
        [
            'an event trigger',
            { type: 'event', filters: { events: [{ name: 'signed up' }, { id: '$pageview' }] } },
            'When an event happens',
            ['signed up', '$pageview'],
        ],
        [
            'a draft whose event filter is not a list',
            { type: 'event', filters: { events: { name: 'signed up' } } },
            'When an event happens',
            [],
        ],
        ['a draft with no filters yet', { type: 'event', filters: null }, 'When an event happens', []],
        ['a trigger type it has no label for', { type: 'sms_reply' }, 'sms_reply', []],
        ['a trigger type named like an object property', { type: '__proto__' }, '__proto__', []],
    ])('workflowTrigger reads %s', (_, trigger, label, eventNames) => {
        expect(workflowTrigger(trigger)).toEqual({ type: trigger.type, label, eventNames })
    })

    it.each([
        ['follows the rate while volume grows', [1, 2, 4], [10, 40, 160], [0.1, 0.05, 0.025]],
        ['leaves out a bucket with no sends', [2, 3], [0, 30], [0.1]],
        ['has no series when no bucket has sends', [2, 3], [0, 0], null],
        ['has no series without sends', [1, 2], null, null],
        ['has no series when the buckets differ', [1, 2], [10], null],
    ])('perSendSeries %s', (_, part, sent, series) => {
        expect(perSendSeries(part, sent)).toEqual(series)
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
