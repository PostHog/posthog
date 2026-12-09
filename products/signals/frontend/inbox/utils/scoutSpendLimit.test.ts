import { mockScoutConfigs } from '../__mocks__/scoutConfigs'
import {
    scoutSpendLimit,
    scoutSpendLimitAmountError,
    scoutSpendLimitRateText,
    scoutSpendLimitUsageText,
} from './scoutSpendLimit'

describe('scout spend limit', () => {
    const limited = (overrides: Partial<(typeof mockScoutConfigs)[number]>): ReturnType<typeof scoutSpendLimit> =>
        scoutSpendLimit({
            ...mockScoutConfigs[0],
            spend_limit_usd: 5,
            spend_limit_window: 'week',
            spend_in_window_usd: 2.137,
            ...overrides,
        })

    test.each([
        ['empty means no limit', null, null],
        ['above zero', 5, null],
        ['rounds up to a cent', 0.005, null],
        ['zero', 0, 'Enter an amount above $0, or leave it empty for no limit.'],
        ['rounds down to zero', 0.004, 'Enter an amount above $0, or leave it empty for no limit.'],
        ['negative', -1, 'Enter an amount above $0, or leave it empty for no limit.'],
        ['too large', 100_000_000, 'Enter an amount up to $99,999,999.99, or leave it empty for no limit.'],
    ])('amount %s', (_name, amount, error) => {
        expect(scoutSpendLimitAmountError(amount)).toEqual(error)
    })

    it('has no limit while either half of the pair is unset', () => {
        expect(limited({ spend_limit_usd: null, spend_limit_window: null })).toBeNull()
    })

    it('describes usage against the limit and its window', () => {
        const limit = limited({ spend_limit_window: 'month', spend_limit_usd: 20 })!

        expect(scoutSpendLimitUsageText(limit)).toEqual('$2.14 of $20.00 spent in the last 30 days')
        expect(scoutSpendLimitRateText(limit)).toEqual('$2.14 of $20.00 a month')
    })
})
