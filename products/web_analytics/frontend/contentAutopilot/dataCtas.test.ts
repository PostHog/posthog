import { dayjs } from 'lib/dayjs'

import { type DataCta, type DataSignals, missingDataCtas } from './dataCtas'

const NOW = dayjs('2026-11-30T12:00:00Z')
const SENDING_EVERYTHING: DataSignals = {
    pageviewLastSeenAt: '2026-11-29T12:00:00Z',
    hasSearchConsole: true,
    hasLogs: true,
}

describe('missingDataCtas', () => {
    it.each<[string, Partial<DataSignals>, DataCta[]]>([
        ['nothing when every source sends', {}, []],
        ['pageviews without a $pageview definition', { pageviewLastSeenAt: 'missing' }, ['pageviews']],
        ['pageviews last seen over 30 days ago', { pageviewLastSeenAt: '2026-10-30T11:00:00Z' }, ['pageviews']],
        ['no pageviews prompt for a definition without a date', { pageviewLastSeenAt: null }, []],
        ['no pageviews prompt while the definition loads', { pageviewLastSeenAt: undefined }, []],
        ['search console when no source is connected', { hasSearchConsole: false }, ['search_console']],
        ['no search console prompt while the sources load', { hasSearchConsole: undefined }, []],
        ['logs when the project has not set them up', { hasLogs: false }, ['logs']],
    ])('shows %s', (_name, signals, expected) => {
        expect(missingDataCtas({ ...SENDING_EVERYTHING, ...signals }, [], NOW)).toEqual(expected)
    })

    it('leaves out the dismissed ones', () => {
        expect(
            missingDataCtas({ pageviewLastSeenAt: 'missing', hasSearchConsole: false, hasLogs: false }, ['logs'], NOW)
        ).toEqual(['pageviews', 'search_console'])
    })
})
