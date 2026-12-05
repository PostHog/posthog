import type { MessagingCountsApi, MessagingMessageApi } from 'products/workflows/frontend/generated/api.schemas'

import { messageStatusLabel, noDeviceRate } from './messagingMetrics'

const counts = (push: Partial<MessagingCountsApi>): MessagingCountsApi =>
    ({ push_sent: 0, push_skipped: 0, push_failed: 0, ...push }) as MessagingCountsApi

describe('messagingMetrics', () => {
    it.each([
        ['counts failed pushes as attempts', { push_skipped: 10, push_failed: 90 }, 0.1],
        ['has no rate without attempts', {}, null],
    ])('noDeviceRate %s', (_, push, rate) => {
        expect(noDeviceRate(counts(push))).toEqual(rate)
    })

    it.each([
        ['a live workflow', { status: 'active', paused: false, broadcast_state: null }, null],
        ['a paused workflow', { status: 'active', paused: true, broadcast_state: null }, 'Paused'],
        ['a draft workflow', { status: 'draft', paused: false, broadcast_state: null }, 'Draft'],
        ['a scheduled broadcast', { status: 'active', paused: false, broadcast_state: 'scheduled' }, 'Scheduled'],
        ['a sent broadcast', { status: 'active', paused: false, broadcast_state: 'sent' }, null],
    ])('messageStatusLabel tags %s', (_, fields, label) => {
        expect(messageStatusLabel(fields as MessagingMessageApi)).toEqual(label)
    })
})
