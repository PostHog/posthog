import { waitFor } from '@testing-library/react'
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { urls } from 'scenes/urls'

import { resumeKeaLoadersErrors, silenceKeaLoadersErrors } from '~/initKea'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { PeopleNewCountApi } from '../../generated/api.schemas'
import { listFiltersLogic } from '../lists/listFiltersLogic'
import { shellScopeLogic } from '../shell/shellScopeLogic'
import { PEOPLE_LIST_FILTERS, peopleListLogic } from './peopleListLogic'
import { peopleNewCountLogic } from './peopleNewCountLogic'
import { PEOPLE_NEW_COUNT_URL, PEOPLE_URL, makePersonListPage } from './testFixtures'

const LIST_PATH = urls.aiObservabilityUsers()
const SELECTION_PARAMS = { date_from: '-24h', filter_test_accounts: 'false', include_anonymous: 'false' }

type Answer = [number, PeopleNewCountApi | Record<string, string>]

describe('peopleNewCountLogic', () => {
    let reads: Record<string, string>[] = []
    let answer: () => Answer | Promise<Answer>
    let logic: ReturnType<typeof peopleNewCountLogic.build>

    async function settle(): Promise<void> {
        await expectLogic(peopleListLogic).toFinishAllListeners()
        await expectLogic(logic).toFinishAllListeners()
    }

    async function mountAt(search: Record<string, string> = {}): Promise<void> {
        router.actions.push(LIST_PATH, search)
        logic = peopleNewCountLogic()
        logic.mount()
        await settle()
    }

    beforeEach(() => {
        localStorage.clear()
        reads = []
        answer = () => [200, { count: 3 }]
        useMocks({
            get: {
                [PEOPLE_URL]: () => [200, makePersonListPage(['person-a'], { count: 120, next: 'next-page' })],
                [PEOPLE_NEW_COUNT_URL]: ({ request }) => {
                    reads.push(Object.fromEntries(new URL(request.url).searchParams))
                    return answer()
                },
            },
        })
        initKeaTests()
    })

    afterEach(() => {
        logic.unmount()
        resumeKeaLoadersErrors()
        jest.restoreAllMocks()
    })

    it('reads the count of the selection without its view or order, showing it as loading until it lands', async () => {
        let release = (): void => {}
        const held = new Promise<void>((resolve) => (release = resolve))
        answer = async () => {
            await held
            return [200, { count: 3 }]
        }
        router.actions.push(LIST_PATH, { person_search: 'ana', view: 'new', order: 'cost' })
        logic = peopleNewCountLogic()
        logic.mount()

        await waitFor(() => expect(peopleListLogic.values.state).toEqual('ready'))
        expect(logic.values.newCountLoad).toEqual({ status: 'loading' })

        release()
        await settle()

        expect(reads).toEqual([{ ...SELECTION_PARAMS, person_search: 'ana' }])
        expect(logic.values.newCountLoad).toEqual({ status: 'ready', value: 3 })
    })

    it('settles a failed read without a toast, and tracks it', async () => {
        silenceKeaLoadersErrors()
        const capture = jest.spyOn(posthog, 'capture')
        const toastError = jest.spyOn(lemonToast, 'error')
        answer = () => [500, { detail: 'boom' }]

        await mountAt()

        expect(logic.values.newCountLoad).toEqual({ status: 'error' })
        expect(capture.mock.calls.filter(([event]) => event.startsWith('llma people'))).toContainEqual([
            'llma people read failed',
            { read: 'new_count' },
        ])
        expect(toastError).not.toHaveBeenCalled()
    })

    it.each([
        ['the view', () => listFiltersLogic(PEOPLE_LIST_FILTERS).actions.toggleQuickFilter('new')],
        ['the order', () => peopleListLogic.actions.setOrder('cost')],
        ['the page', () => peopleListLogic.actions.setPageIndex(1)],
    ])('does not read again when %s changes', async (_name, change) => {
        await mountAt()

        change()
        await settle()

        expect(reads).toHaveLength(1)
        expect(logic.values.newCountLoad).toEqual({ status: 'ready', value: 3 })
    })

    it.each([
        [
            'the person search',
            () => listFiltersLogic(PEOPLE_LIST_FILTERS).actions.setSearch('ana'),
            { person_search: 'ana' },
        ],
        [
            'the anonymous switch',
            () => peopleListLogic.actions.setIncludeAnonymous(true),
            { include_anonymous: 'true' },
        ],
        ['the date range', () => shellScopeLogic.actions.setDateRange('-7d', null), { date_from: '-7d' }],
        ['a reload', () => peopleListLogic.actions.reload(), {}],
    ])('reads again on %s', async (_name, change, params) => {
        await mountAt()

        change()
        await settle()

        expect(reads).toEqual([SELECTION_PARAMS, { ...SELECTION_PARAMS, ...params }])
    })
})
