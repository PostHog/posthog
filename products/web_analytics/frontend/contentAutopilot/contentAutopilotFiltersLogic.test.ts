import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { teamLogic } from 'scenes/teamLogic'

import { initKeaTests } from '~/test/init'

import { contentAutopilotFiltersLogic } from './contentAutopilotFiltersLogic'

jest.mock('lib/lemon-ui/LemonToast/LemonToast', () => ({ lemonToast: { error: jest.fn() } }))

describe('contentAutopilotFiltersLogic', () => {
    let logic: ReturnType<typeof contentAutopilotFiltersLogic.build>

    beforeEach(() => {
        // The branded segment persists in local storage, so a choice made in one test must not leak into the next.
        localStorage.clear()
        jest.mocked(lemonToast.error).mockClear()
        initKeaTests()
    })

    afterEach(() => {
        logic?.unmount()
    })

    it.each([
        [
            'every filter',
            '/web/ai-visibility?date_from=2026-10-01&date_to=2026-10-07&engine=claude-web-search&topic=Pricing&branded=all',
            {
                dateFrom: '2026-10-01',
                dateTo: '2026-10-07',
                engine: 'claude-web-search',
                topic: 'Pricing',
                branded: 'all',
            },
        ],
        [
            'an empty topic',
            '/web/ai-visibility?topic=',
            { dateFrom: '-30d', dateTo: null, engine: null, topic: '', branded: 'non_branded' },
        ],
        [
            'values it does not know',
            '/web/ai-visibility?date_from=-24h&days=soon&branded=maybe',
            { dateFrom: '-30d', dateTo: null, engine: null, topic: null, branded: 'non_branded' },
        ],
        [
            'the days of a link from before the date range',
            '/web/ai-visibility?days=7',
            { dateFrom: '-7d', dateTo: null, engine: null, topic: null, branded: 'non_branded' },
        ],
        [
            'a range longer than the API serves',
            '/web/ai-visibility?date_from=-200d',
            { dateFrom: '-30d', dateTo: null, engine: null, topic: null, branded: 'non_branded' },
        ],
        [
            'a range in weeks longer than the API serves',
            '/web/ai-visibility?date_from=-14w',
            { dateFrom: '-30d', dateTo: null, engine: null, topic: null, branded: 'non_branded' },
        ],
        [
            'a range in weeks the API serves',
            '/web/ai-visibility?date_from=-12w',
            { dateFrom: '-12w', dateTo: null, engine: null, topic: null, branded: 'non_branded' },
        ],
        [
            'the days of an old link longer than the API serves',
            '/web/ai-visibility?days=200',
            { dateFrom: '-30d', dateTo: null, engine: null, topic: null, branded: 'non_branded' },
        ],
        [
            'a range that ends before it starts',
            '/web/ai-visibility?date_from=2026-10-07&date_to=2026-10-01',
            { dateFrom: '-30d', dateTo: null, engine: null, topic: null, branded: 'non_branded' },
        ],
        [
            'a range that starts after today',
            '/web/ai-visibility?date_from=2999-01-01',
            { dateFrom: '-30d', dateTo: null, engine: null, topic: null, branded: 'non_branded' },
        ],
        [
            'a prompt page',
            '/web/ai-visibility/prompts/abc?date_from=-90d&engine=exa-answer',
            { dateFrom: '-90d', dateTo: null, engine: 'exa-answer', topic: null, branded: 'non_branded' },
        ],
        [
            'a brand page',
            '/web/ai-visibility/brands/abc?date_from=-7d&topic=Pricing&branded=all',
            { dateFrom: '-7d', dateTo: null, engine: null, topic: 'Pricing', branded: 'all' },
        ],
    ])('reads %s from the URL', async (_, url, expected) => {
        router.actions.push(url)
        logic = contentAutopilotFiltersLogic()
        logic.mount()

        await expectLogic(logic).toMatchValues({ filters: expected })
    })

    it.each([
        ['keeps a start date that is today in the project timezone', 'Pacific/Kiritimati', '2026-11-29'],
        ['drops a start date that is tomorrow in the project timezone', 'Pacific/Honolulu', '-30d'],
    ])('%s', async (_, timezone, expectedDateFrom) => {
        // 20:00 UTC on Nov 28 is Nov 29 in Kiritimati (UTC+14) and still Nov 28 in Honolulu (UTC-10).
        jest.useFakeTimers({
            now: new Date('2026-11-28T20:00:00Z'),
            doNotFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'setImmediate', 'queueMicrotask'],
        })
        try {
            teamLogic.mount()
            teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, timezone })
            router.actions.push('/web/ai-visibility?date_from=2026-11-29')
            logic = contentAutopilotFiltersLogic()
            logic.mount()

            await expectLogic(logic).toMatchValues({ dateFrom: expectedDateFrom })
        } finally {
            jest.useRealTimers()
        }
    })

    it('keeps a URL range whose end date is after today, as the API reads that end as today', async () => {
        jest.useFakeTimers({
            now: new Date('2026-12-03T12:00:00Z'),
            doNotFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'setImmediate', 'queueMicrotask'],
        })
        try {
            router.actions.push('/web/ai-visibility?date_from=2026-12-01&date_to=2027-12-01')
            logic = contentAutopilotFiltersLogic()
            logic.mount()

            await expectLogic(logic).toMatchValues({
                filters: expect.objectContaining({ dateFrom: '2026-12-01', dateTo: '2027-12-01' }),
            })
        } finally {
            jest.useRealTimers()
        }
    })

    it('writes the filters to the URL and keeps the other params, the open tab included', async () => {
        router.actions.push('/web/ai-visibility', { other: 'kept', tab: 'rankings', days: 7 })
        logic = contentAutopilotFiltersLogic()
        logic.mount()

        logic.actions.setDates('2026-10-01', '2026-10-07', 'overview')
        logic.actions.setEngine('exa-answer', 'overview')
        logic.actions.setTopic('', 'overview')
        logic.actions.setBrandedSegment('branded', 'overview')
        await expectLogic(logic).toFinishAllListeners()

        expect(router.values.location.pathname).toMatch(/\/web\/ai-visibility$/)
        expect(router.values.searchParams).toEqual({
            other: 'kept',
            tab: 'rankings',
            date_from: '2026-10-01',
            date_to: '2026-10-07',
            engine: 'exa-answer',
            topic: '',
            branded: 'branded',
        })

        logic.actions.setDates('-30d', null, 'overview')
        logic.actions.setEngine(null, 'overview')
        logic.actions.setTopic(null, 'overview')
        await expectLogic(logic).toFinishAllListeners()
        expect(router.values.searchParams).toEqual({ other: 'kept', tab: 'rankings', branded: 'branded' })
    })

    it.each([
        ['longer than the API serves', '-180d', null],
        ['longer than the API serves, as two dates', '2026-01-01', '2026-06-01'],
        ['in hours', '-24h', null],
    ])('keeps the current range and says why when the picked one is %s', async (_, dateFrom, dateTo) => {
        router.actions.push('/web/ai-visibility')
        logic = contentAutopilotFiltersLogic()
        logic.mount()

        logic.actions.pickDates(dateFrom, dateTo, 'overview')
        await expectLogic(logic)
            .toFinishAllListeners()
            .toNotHaveDispatchedActions(['setDates'])
            .toMatchValues({ dateFrom: '-30d', dateTo: null })
        expect(lemonToast.error).toHaveBeenCalledTimes(1)

        logic.actions.pickDates('-90d', null, 'overview')
        await expectLogic(logic).toFinishAllListeners().toMatchValues({ dateFrom: '-90d', dateTo: null })
    })

    it('leaves URLs outside AI visibility alone', async () => {
        router.actions.push('/web')
        logic = contentAutopilotFiltersLogic()
        logic.mount()

        logic.actions.setEngine('exa-answer', 'overview')
        await expectLogic(logic).toFinishAllListeners()

        expect(router.values.location.pathname).toMatch(/\/web$/)
        expect(router.values.searchParams).toEqual({})
    })
})
