import type { MessagingCountsApi } from 'products/workflows/frontend/generated/api.schemas'

import { noDeviceRate } from './messagingMetrics'

const counts = (push: Partial<MessagingCountsApi>): MessagingCountsApi =>
    ({ push_sent: 0, push_skipped: 0, push_failed: 0, ...push }) as MessagingCountsApi

describe('messagingMetrics', () => {
    it.each([
        ['counts failed pushes as attempts', { push_skipped: 10, push_failed: 90 }, 0.1],
        ['has no rate without attempts', {}, null],
    ])('noDeviceRate %s', (_, push, rate) => {
        expect(noDeviceRate(counts(push))).toEqual(rate)
    })
})
