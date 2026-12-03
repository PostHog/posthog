import { METRIC_FORMATTERS } from './metricSpec'

describe('METRIC_FORMATTERS', () => {
    test('duration reads the value as seconds', () => {
        expect(METRIC_FORMATTERS.duration(105.83)).toEqual('1m\u00a045s')
    })
})
