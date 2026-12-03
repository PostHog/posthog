import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { transactionalEmailLogLogic } from './transactionalEmailLogLogic'

const NOW = '2026-03-15T12:00:00.000Z'
const LATER = '2026-03-15T12:05:00.000Z'
const LAST_WEEK = { date_from: '2026-03-08T00:00:00.000Z', date_to: NOW, limit: '50' }

const setSendLinks = (on: boolean): void =>
    featureFlagLogic.actions.setFeatureFlags(on ? [FEATURE_FLAGS.WORKFLOWS_EMAIL_SEND_LINKS] : [], {
        [FEATURE_FLAGS.WORKFLOWS_EMAIL_SEND_LINKS]: on,
    })

const sends = (n: number): { message_id: string }[] => Array.from({ length: n }, (_, i) => ({ message_id: `msg-${i}` }))

describe('transactionalEmailLogLogic', () => {
    let logic: ReturnType<typeof transactionalEmailLogLogic.build>
    let requests: Record<string, string>[]
    let response: [number, unknown]

    beforeEach(async () => {
        jest.useFakeTimers({
            now: new Date(NOW),
            doNotFake: ['nextTick', 'queueMicrotask', 'setImmediate', 'setTimeout', 'clearTimeout'],
        })
        requests = []
        response = [200, { results: sends(2), has_more: false }]
        useMocks({
            get: {
                '/api/projects/:team_id/transactional_email_log/': ({ request }) => {
                    requests.push(Object.fromEntries(new URL(request.url).searchParams))
                    return response
                },
            },
        })
        initKeaTests()
        featureFlagLogic.mount()
        setSendLinks(true)
        router.actions.push('/transactional/log', { tab: 'sends' })
        logic = transactionalEmailLogLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
    })

    afterEach(() => logic.unmount())

    it('loads the last week of sends on open, and queries each filter change from the first page', async () => {
        expect(requests).toEqual([{ ...LAST_WEEK, offset: '0' }])
        expect(logic.values.emails.map((e) => e.message_id)).toEqual(['msg-0', 'msg-1'])

        logic.actions.setPage(2)
        await expectLogic(logic).toFinishAllListeners()
        logic.actions.setFilters({ search: '  ada@example' })
        logic.actions.setFilters({ search: '  ada@example.com ', status: 'bounced', workflowId: 'flow-1' })
        await expectLogic(logic).toFinishAllListeners()

        expect(requests.slice(2)).toEqual([
            { ...LAST_WEEK, offset: '0', search: 'ada@example.com', status: 'bounced', workflow_id: 'flow-1' },
        ])
        expect(logic.values.filters.page).toBe(1)
    })

    it.each([
        ['a search of only spaces', { search: '   ' }, false],
        ['a status', { status: 'failed' as const }, true],
        ['an email', { workflowId: 'flow-1' }, true],
        ['a date range', { dateFrom: '-1d' }, false],
    ])('tells whether %s narrows the list', (_, filters, filtered) => {
        logic.actions.setFilters(filters)
        expect(logic.values.isFiltered).toBe(filtered)
    })

    it.each([
        ['-90d', '2026-04-01', '2026-02-13T12:00:00.000Z', NOW],
        ['2026-03-10', '2026-03-12', '2026-03-10T00:00:00.000Z', '2026-03-12T00:00:00.000Z'],
    ])('queries %s to %s within what the log keeps', async (dateFrom, dateTo, date_from, date_to) => {
        logic.actions.setFilters({ dateFrom, dateTo })
        await expectLogic(logic).toFinishAllListeners()
        expect(requests.at(-1)).toEqual({ ...LAST_WEEK, date_from, date_to, offset: '0' })
    })

    it('pages through one fixed window, counts "N+" while more exist, and refresh starts a new window', async () => {
        response = [200, { results: sends(50), has_more: true }]
        logic.actions.loadEmails()
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.pagination).toMatchObject({ currentPage: 1, entryCount: 51, entryCountIsLowerBound: true })

        jest.setSystemTime(new Date(LATER))
        response = [200, { results: sends(3), has_more: false }]
        logic.actions.setPage(2)
        await expectLogic(logic).toFinishAllListeners()
        expect(requests.at(-1)).toEqual({ ...LAST_WEEK, offset: '50' })
        expect(logic.values.pagination).toMatchObject({ currentPage: 2, entryCount: 53, entryCountIsLowerBound: false })

        logic.actions.refresh()
        await expectLogic(logic).toFinishAllListeners()
        expect(requests.at(-1)).toEqual({ ...LAST_WEEK, date_to: LATER, offset: '0' })
        expect(logic.values.filters.page).toBe(1)
    })

    it('shows a failed load until a retry succeeds', async () => {
        response = [500, { detail: 'boom' }]
        logic.actions.refresh()
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.pageFailed).toBe(true)

        response = [200, { results: sends(1), has_more: false }]
        logic.actions.loadEmails()
        expect(logic.values.pageFailed).toBe(false)
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.emails.map((e) => e.message_id)).toEqual(['msg-0'])
    })

    it('writes every filter but the search to the URL, keeping params it does not own, and a new status drops the reason', async () => {
        logic.actions.setFilters({
            search: 'ada@example.com',
            status: 'bounced',
            reason: 'soft',
            workflowId: 'flow-1',
            dateFrom: '-14d',
            dateTo: '2026-03-14',
        })
        logic.actions.setPage(3)
        expect(router.values.searchParams).toEqual({
            tab: 'sends',
            status: 'bounced',
            reason: 'soft',
            email: 'flow-1',
            date_from: '-14d',
            date_to: '2026-03-14',
            page: 3,
        })

        logic.actions.setFilters({ status: null, workflowId: null, dateFrom: '-7d', dateTo: null })
        expect(router.values.searchParams).toEqual({ tab: 'sends' })
    })

    it("lists only one email's sends on its own page, with the other filters read from and written to that page", async () => {
        router.actions.push('/transactional/code-emails/code-1', { tab: 'sends', status: 'bounced', date_from: '-3d' })
        const scoped = transactionalEmailLogLogic({ workflowId: 'flow-1' })
        scoped.mount()
        await expectLogic(scoped).toFinishAllListeners()

        expect(requests.at(-1)).toEqual({
            ...LAST_WEEK,
            date_from: '2026-03-12T00:00:00.000Z',
            status: 'bounced',
            workflow_id: 'flow-1',
            offset: '0',
        })

        scoped.actions.setFilters({ workflowId: null, status: null })
        await expectLogic(scoped).toFinishAllListeners()

        expect(requests.at(-1)).toEqual({
            ...LAST_WEEK,
            date_from: '2026-03-12T00:00:00.000Z',
            workflow_id: 'flow-1',
            offset: '0',
        })
        expect(router.values.searchParams).toEqual({ tab: 'sends', date_from: '-3d' })
        scoped.unmount()
    })

    it.each([
        ['page=4', '150', 'sending_paused'],
        ['page=0', '0', 'transactional_email_paused'],
        ['page=abc', '0', 'sandbox_recipient_not_member'],
    ])('reads filters from a shared link with %s at offset %s and the %s reason', async (pageParam, offset, reason) => {
        logic.actions.setFilters({ search: 'ada' })
        await expectLogic(logic).toFinishAllListeners()

        router.actions.push(
            `/transactional/log?status=failed&reason=${reason}&email=flow-2&date_from=-3d&date_to=2026-03-14&${pageParam}`
        )
        await expectLogic(logic).toFinishAllListeners()

        expect(requests.at(-1)).toEqual({
            search: 'ada',
            status: 'failed',
            reason,
            workflow_id: 'flow-2',
            date_from: '2026-03-12T00:00:00.000Z',
            date_to: '2026-03-14T00:00:00.000Z',
            limit: '50',
            offset,
        })
    })

    it.each([
        ['without the send links flag', false, 'status=failed&reason=sending_paused', { status: 'failed' }],
        ['without a status', true, 'reason=soft', {}],
        ['under a status it does not belong to', true, 'status=failed&reason=soft', { status: 'failed' }],
    ])(
        'ignores the reason of a shared link %s, whose page shows no Reason filter',
        async (_name, sendLinks, query, sent) => {
            setSendLinks(sendLinks)

            router.actions.push(`/transactional/log?${query}`)
            await expectLogic(logic).toFinishAllListeners()

            expect(requests.at(-1)).toEqual({
                ...sent,
                date_from: LAST_WEEK.date_from,
                date_to: NOW,
                limit: '50',
                offset: '0',
            })
            expect(logic.values.filters.reason).toBeNull()
        }
    )
})
