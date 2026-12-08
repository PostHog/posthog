import { scheduleOverrunMessage } from './scheduleOverrunMessage'

describe('scheduleOverrunMessage', () => {
    it.each([
        [
            900,
            2460,
            'Models set to refresh every 15 minutes took 41m to run, so the next refresh of this model may have been skipped.',
        ],
        [
            21600,
            21960,
            'Models set to refresh every 6 hours took 6h\u00a06m to run, so the next refresh of this model may have been skipped.',
        ],
        [
            900,
            910,
            'Models set to refresh every 15 minutes took 15m\u00a010s to run, so the next refresh of this model may have been skipped.',
        ],
    ])('describes a run of %s second models that took %s seconds', (intervalSeconds, durationSeconds, expected) => {
        expect(scheduleOverrunMessage(intervalSeconds, durationSeconds)).toEqual(expected)
    })
})
