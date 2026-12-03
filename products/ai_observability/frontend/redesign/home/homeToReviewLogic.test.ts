import { waitFor } from '@testing-library/react'
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { urls } from 'scenes/urls'

import { resumeKeaLoadersErrors, silenceKeaLoadersErrors } from '~/initKea'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { TraceListApi } from '../../generated/api.schemas'
import { shellScopeLogic } from '../shell/shellScopeLogic'
import { traceReviewChangesLogic } from '../trace/traceReviewChangesLogic'
import {
    TRACE_CELL_URLS,
    makeTraceListItem,
    makeTracePersonItem,
    makeTracePreview,
    ready,
} from '../traces/testFixtures'
import { homeToReviewLogic } from './homeToReviewLogic'

const TRACES_URL = '/api/projects/:team_id/ai_observability/traces/'

const PAGE: TraceListApi = {
    items: [
        makeTraceListItem({ id: 'late', createdAt: '2026-11-19T10:00:00Z', hasError: true }),
        makeTraceListItem({ id: 'early', createdAt: '2026-11-19T08:00:00Z', isSlow: true }),
    ],
    counts: null,
    nextCursor: null,
    slowAfterMs: 10000,
}

type Answer = [number, unknown]

describe('homeToReviewLogic', () => {
    let listRequests: Record<string, string>[]
    let listSignals: AbortSignal[]
    let listAnswer: () => Answer | Promise<Answer>
    let cellBodies: Record<'previews' | 'people', unknown[]>
    let previewsFail: boolean
    let logic: ReturnType<typeof homeToReviewLogic.build>

    async function mount(): Promise<void> {
        logic = homeToReviewLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
    }

    beforeEach(() => {
        localStorage.clear()
        listRequests = []
        listSignals = []
        listAnswer = () => [200, PAGE]
        cellBodies = { previews: [], people: [] }
        previewsFail = false
        useMocks({
            get: {
                [TRACES_URL]: ({ request }) => {
                    listRequests.push(Object.fromEntries(new URL(request.url).searchParams))
                    listSignals.push(request.signal)
                    return listAnswer()
                },
            },
            post: {
                [TRACE_CELL_URLS.previews]: async ({ request }: { request: Request }) => {
                    const body: { trace_ids: string[] } = await request.json()
                    cellBodies.previews.push(body)
                    if (previewsFail) {
                        return [500, { detail: 'boom' }]
                    }
                    return [200, { items: body.trace_ids.map((id) => makeTracePreview(id)) }]
                },
                [TRACE_CELL_URLS.people]: async ({ request }: { request: Request }) => {
                    const body: { trace_ids: string[] } = await request.json()
                    cellBodies.people.push(body)
                    return [200, { items: body.trace_ids.map((id) => makeTracePersonItem(id)) }]
                },
            },
        })
        initKeaTests()
        router.actions.push(urls.aiObservabilityDashboard())
    })

    afterEach(() => {
        logic.unmount()
        resumeKeaLoadersErrors()
    })

    it('reads the needs review view with six traces and the shell scope', async () => {
        await mount()

        expect(listRequests).toEqual([
            { view: 'needs_review', limit: '6', date_from: '-24h', filter_test_accounts: 'false' },
        ])
        expect(logic.values).toMatchObject({ items: PAGE.items, itemsLoading: false, failure: null })

        shellScopeLogic.actions.setDateRange('-7d', '-1d')
        shellScopeLogic.actions.setFilterTestAccounts(true)
        await expectLogic(logic).toFinishAllListeners()

        expect(listRequests.at(-1)).toEqual({
            view: 'needs_review',
            limit: '6',
            date_from: '-7d',
            date_to: '-1d',
            filter_test_accounts: 'true',
        })
    })

    it.each([
        { status: 403, failure: 'forbidden' },
        { status: 500, failure: 'error' },
    ])('a $status sets failure $failure', async ({ status, failure }) => {
        silenceKeaLoadersErrors()
        listAnswer = () => [status, { detail: 'nope' }]
        await mount()

        expect(logic.values).toMatchObject({ failure, items: null })
    })

    it('reads the traces again when a review is saved or removed', async () => {
        await mount()

        traceReviewChangesLogic.actions.reviewChanged('late')
        await expectLogic(logic).toFinishAllListeners()

        expect(listRequests).toHaveLength(2)
    })

    it("reads previews and people for the page's trace ids", async () => {
        await mount()
        await waitFor(() => expect(logic.values.people.size).toBe(2))

        expect(cellBodies).toEqual({
            previews: [{ trace_ids: ['late', 'early'] }],
            people: [
                {
                    trace_ids: ['late', 'early'],
                    earliest_created_at: '2026-11-19T08:00:00Z',
                    latest_created_at: '2026-11-19T10:00:00Z',
                },
            ],
        })
        expect(logic.values.previews).toEqual(
            new Map([
                ['late', ready(makeTracePreview('late'))],
                ['early', ready(makeTracePreview('early'))],
            ])
        )
        expect(logic.values.people).toEqual(
            new Map([
                ['late', ready(makeTracePersonItem('late').person)],
                ['early', ready(makeTracePersonItem('early').person)],
            ])
        )
    })

    it('fails only the previews when the preview read fails, and keeps the people', async () => {
        previewsFail = true
        await mount()
        await waitFor(() => expect(logic.values.previews.get('late')?.status).toBe('error'))
        await waitFor(() => expect(logic.values.people.size).toBe(2))

        expect([...logic.values.previews.values()].map((load) => load.status)).toEqual(['error', 'error'])
        expect(logic.values.people.get('late')).toEqual(ready(makeTracePersonItem('late').person))
    })

    it('a range change aborts the previous read', async () => {
        let release = (): void => {}
        const held = new Promise<void>((resolve) => (release = resolve))
        listAnswer = async () => {
            await held
            return [200, PAGE]
        }
        logic = homeToReviewLogic()
        logic.mount()

        shellScopeLogic.actions.setDateRange('-7d', null)
        await waitFor(() => expect(listSignals).toHaveLength(2))

        expect(listSignals.map((signal) => signal.aborted)).toEqual([true, false])
        release()
        await expectLogic(logic).toFinishAllListeners()
    })

    it('viewAllHref is the traces list with view=needs_review and the range', async () => {
        await mount()

        expect(logic.values.viewAllHref).toBe(
            '/ai-observability/traces?date_from=-24h&filter_test_accounts=false&view=needs_review'
        )
    })

    it('traceHref adds trace and ts=createdAt', async () => {
        await mount()

        expect(logic.values.traceHref(PAGE.items[0])).toBe(
            '/ai-observability/traces?date_from=-24h&filter_test_accounts=false&view=needs_review&trace=late&ts=2026-11-19T10%3A00%3A00Z'
        )
    })
})
