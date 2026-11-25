import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { urls } from 'scenes/urls'

import { resumeKeaLoadersErrors, silenceKeaLoadersErrors } from '~/initKea'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { AnyPropertyFilter, PropertyFilterType, PropertyOperator } from '~/types'

import { PeopleOrderApi, type PersonListApi } from '../../generated/api.schemas'
import { listFiltersLogic } from '../lists/listFiltersLogic'
import { shellScopeLogic } from '../shell/shellScopeLogic'
import { PEOPLE_LIST_FILTERS, peopleListLogic } from './peopleListLogic'
import { PEOPLE_NEW_COUNT_URL, PEOPLE_URL, makePersonListPage } from './testFixtures'

const LIST_PATH = urls.aiObservabilityUsers()
const PAGE = makePersonListPage(['person-a', 'person-b'], { count: 120, counts: { anonymous: 2 }, lookbackDays: 45 })
const FIRST_PAGE_PARAMS = {
    date_from: '-24h',
    filter_test_accounts: 'false',
    include_anonymous: 'false',
    limit: '50',
    offset: '0',
}
const MODEL_FILTER: AnyPropertyFilter = {
    key: '$ai_model',
    value: ['gpt-4'],
    operator: PropertyOperator.Exact,
    type: PropertyFilterType.Event,
}

type Answer = [number, PersonListApi | { detail: string }]

// Answers as the server does: in the order asked for, or last seen, with a link to each page next to this one.
function answered(page: PersonListApi, params: URLSearchParams): PersonListApi {
    const offset = Number(params.get('offset') ?? 0)
    const limit = Number(params.get('limit'))
    const link = (to: number): string => `http://testserver/api/projects/1/ai_observability/people/?offset=${to}`
    return {
        ...page,
        order: params.get('order') === 'cost' ? PeopleOrderApi.Cost : PeopleOrderApi.LastSeen,
        next: offset + limit < page.count ? link(offset + limit) : null,
        previous: offset > 0 ? link(Math.max(0, offset - limit)) : null,
    }
}

describe('peopleListLogic', () => {
    let requests: Record<string, string>[] = []
    let answer: (params: URLSearchParams) => Answer
    let logic: ReturnType<typeof peopleListLogic.build>

    const ids = (): string[] => logic.values.items.map((item) => item.id)
    const filtersLogic = (): ReturnType<typeof listFiltersLogic.build> => listFiltersLogic(PEOPLE_LIST_FILTERS)
    const urlParam = (name: string): string | null => new URLSearchParams(router.values.location.search).get(name)

    async function mountAt(url: string): Promise<void> {
        router.actions.push(url)
        logic = peopleListLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
    }

    beforeEach(() => {
        localStorage.clear()
        requests = []
        answer = (params) => [200, answered(PAGE, params)]
        useMocks({
            get: {
                [PEOPLE_URL]: ({ request }) => {
                    const params = new URL(request.url).searchParams
                    requests.push(Object.fromEntries(params))
                    return answer(params)
                },
                [PEOPLE_NEW_COUNT_URL]: () => [200, { count: 4 }],
            },
        })
        initKeaTests()
    })

    afterEach(() => {
        logic.unmount()
        resumeKeaLoadersErrors()
        jest.restoreAllMocks()
    })

    it("loads the first page in the shell's range without anonymous people, sorted as the server chose", async () => {
        await mountAt(LIST_PATH)

        expect(requests).toEqual([FIRST_PAGE_PARAMS])
        expect(ids()).toEqual(['person-a', 'person-b'])
        expect(logic.values).toMatchObject({
            lookbackDays: 45,
            needsIdentification: false,
            order: null,
            sortedBy: 'last_seen',
            includeAnonymous: false,
            state: 'ready',
            pageIndex: 0,
            canShowPrevious: false,
            canShowNext: true,
        })
    })

    it('reads its order and anonymous switch from the url', async () => {
        await mountAt(`${LIST_PATH}?order=cost&include_anonymous=true`)

        expect(requests).toEqual([{ ...FIRST_PAGE_PARAMS, order: 'cost', include_anonymous: 'true' }])
        expect(logic.values).toMatchObject({ sortedBy: 'cost', includeAnonymous: true })
    })

    it('steps to another page without writing it to the url', async () => {
        await mountAt(LIST_PATH)

        logic.actions.setPageIndex(1)
        await expectLogic(logic).toFinishAllListeners()

        expect(requests.at(-1)).toEqual({ ...FIRST_PAGE_PARAMS, offset: '50' })
        expect(logic.values).toMatchObject({ pageIndex: 1, canShowPrevious: true, canShowNext: true })
        expect(urlParam('offset')).toBeNull()
    })

    it('offers no next page the server does not link, whatever the count', async () => {
        answer = () => [200, makePersonListPage(['person-a'], { count: 20000, next: null })]

        await mountAt(LIST_PATH)

        expect(logic.values.canShowNext).toBe(false)
    })

    it.each([
        ['the order', () => logic.actions.setOrder('cost'), { order: 'cost' }, { order: 'cost' }],
        [
            'the anonymous switch',
            () => logic.actions.setIncludeAnonymous(true),
            { include_anonymous: 'true' },
            { include_anonymous: 'true' },
        ],
        [
            'a property filter',
            () => filtersLogic().actions.setPropertyFilters([MODEL_FILTER]),
            { properties: JSON.stringify([MODEL_FILTER]) },
            {},
        ],
        ['the date range', () => shellScopeLogic.actions.setDateRange('-7d', null), { date_from: '-7d' }, {}],
    ])('reads page one when %s changes, and writes it to the url', async (_name, change, params, url) => {
        await mountAt(LIST_PATH)
        logic.actions.setPageIndex(1)
        await expectLogic(logic).toFinishAllListeners()

        change()
        await expectLogic(logic).toFinishAllListeners()

        expect(requests.at(-1)).toEqual({ ...FIRST_PAGE_PARAMS, ...params })
        expect(logic.values.pageIndex).toEqual(0)
        for (const [name, value] of Object.entries(url)) {
            expect(urlParam(name)).toEqual(value)
        }
    })

    it('sends the new people view', async () => {
        await mountAt(LIST_PATH)

        filtersLogic().actions.toggleQuickFilter('new')
        await expectLogic(logic).toFinishAllListeners()

        expect(requests.at(-1)).toEqual({ ...FIRST_PAGE_PARAMS, view: 'new' })
        expect(urlParam('view')).toEqual('new')
    })

    it('sends a person search once typing settles, as person_search', async () => {
        await mountAt(LIST_PATH)

        filtersLogic().actions.setSearchDraft('ana@')
        expect(requests).toHaveLength(1)
        await expectLogic(filtersLogic()).toFinishAllListeners()
        await expectLogic(logic).toFinishAllListeners()

        expect(requests.at(-1)).toEqual({ ...FIRST_PAGE_PARAMS, person_search: 'ana@' })
        expect(urlParam('person_search')).toEqual('ana@')
    })

    it.each([
        ['every person in range is anonymous', '', { needsIdentification: true }, 'empty', true],
        ['nothing narrows the list', '', {}, 'empty', false],
        ['a person search is on', 'person_search=ana', {}, 'empty-filtered', false],
        ['the new people view is on', 'view=new', {}, 'empty-filtered', false],
        [
            'a property filter is on',
            `filters=${encodeURIComponent(JSON.stringify([MODEL_FILTER]))}`,
            {},
            'empty-filtered',
            false,
        ],
    ])('shows an empty list when %s', async (_name, query, overrides, state, needsIdentification) => {
        answer = () => [200, makePersonListPage([], overrides)]

        await mountAt(`${LIST_PATH}?${query}`)

        expect(logic.values).toMatchObject({ state, needsIdentification })
    })

    it('shows the error without a toast when the first page fails', async () => {
        silenceKeaLoadersErrors()
        const toastError = jest.spyOn(lemonToast, 'error')
        answer = () => [500, { detail: 'boom' }]

        await mountAt(LIST_PATH)

        expect(logic.values).toMatchObject({ items: [], state: 'error' })
        expect(toastError).not.toHaveBeenCalled()
    })

    it('keeps the rows and the pager and toasts once when another page fails', async () => {
        silenceKeaLoadersErrors()
        const toastError = jest.spyOn(lemonToast, 'error')
        await mountAt(LIST_PATH)
        answer = () => [500, { detail: 'boom' }]

        logic.actions.setPageIndex(1)
        await expectLogic(logic).toFinishAllListeners()

        expect(ids()).toEqual(['person-a', 'person-b'])
        expect(logic.values).toMatchObject({ state: 'ready', pageIndex: 0 })
        expect(toastError).toHaveBeenCalledTimes(1)
    })

    it("keeps the open person from the url across a reload, opens another on click without the first one's trace, and tracks each opening", async () => {
        const capture = jest.spyOn(posthog, 'capture')
        await mountAt(`${LIST_PATH}?person=person-b&trace=trace-1&ts=2026-11-24T16:40:00Z`)
        expect(logic.values.openPersonId).toEqual('person-b')

        logic.actions.reload()
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.openPersonId).toEqual('person-b')

        logic.actions.openPerson('person-a')
        expect(urlParam('person')).toEqual('person-a')
        expect([urlParam('trace'), urlParam('ts')]).toEqual([null, null])
        expect(logic.values.openPersonId).toEqual('person-a')
        expect(requests).toHaveLength(2)

        logic.actions.openPerson(null)
        expect(logic.values.openPersonId).toBeNull()
        expect(capture.mock.calls.filter(([event]) => event === 'llma person opened')).toEqual([
            ['llma person opened', { trigger: 'url' }],
            ['llma person opened', { trigger: 'row' }],
        ])
    })

    it('tracks each loaded page with the order the server applied, and each failure', async () => {
        silenceKeaLoadersErrors()
        const capture = jest.spyOn(posthog, 'capture')
        await mountAt(LIST_PATH)
        answer = () => [500, { detail: 'boom' }]
        logic.actions.setIncludeAnonymous(true)
        await expectLogic(logic).toFinishAllListeners()

        expect(capture.mock.calls.filter(([event]) => event.startsWith('llma people'))).toEqual([
            [
                'llma people list loaded',
                { count: 120, order: 'last_seen', include_anonymous: false, load_ms: expect.any(Number) },
            ],
            ['llma people read failed', { read: 'list' }],
        ])
    })
})
