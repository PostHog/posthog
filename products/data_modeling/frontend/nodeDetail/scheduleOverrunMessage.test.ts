import { scheduleOverrunMessage } from './scheduleOverrunMessage'

describe('scheduleOverrunMessage', () => {
    it.each([
        [
            900,
            1,
            'The schedule that refreshes this model every 15 minutes skipped 1 refresh, because the run before it was still going.',
        ],
        [
            3600,
            2,
            'The schedule that refreshes this model every hour skipped 2 refreshes, because the run before them was still going.',
        ],
    ])('describes %s second models that skipped %s refreshes', (intervalSeconds, skippedRefreshes, expected) => {
        expect(scheduleOverrunMessage(intervalSeconds, skippedRefreshes)).toEqual(expected)
    })
})
