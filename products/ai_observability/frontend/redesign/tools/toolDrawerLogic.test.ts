import { waitFor } from '@testing-library/react'
import { combineUrl, router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { urls } from 'scenes/urls'

import { resumeKeaLoadersErrors, silenceKeaLoadersErrors } from '~/initKea'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { TracePageRequestApi, ToolListItemApi } from '../../generated/api.schemas'
import { diagnosticsDrawerLogic } from '../diagnostics/diagnosticsDrawerLogic'
import { shellScopeLogic } from '../shell/shellScopeLogic'
import { TRACE_CELL_URLS, makeTraceListPage, makeTracePreview } from '../traces/testFixtures'
import { TOOL_DETAIL_URL, makeToolDetail, makeToolListItem } from './testFixtures'
import { toolDrawerLogic } from './toolDrawerLogic'

const LIST_PATH = urls.aiObservabilityTools()
const TRACES_URL = '/api/projects/:team_id/ai_observability/traces/'
const NAME = 'lookup/order café'
// A key as the server hands it out: 16 lowercase hex digits of a hash of the tool's name.
const NAME_KEY = '0e1f2a3b4c5d6e7f'
const TRACE_CALLS_URL = '/api/projects/:team_id/ai_observability/tools/trace_calls/'
const SELECTION = { date_from: '-30d', filter_test_accounts: 'true' }
const LIST_URL = combineUrl(LIST_PATH, { ...SELECTION, tool_search: 'lookup' }).url
const NARROWER_RANGE = '-14d'
const TOO_LONG_RANGE = '-365d'
const RANGE_TOO_LONG = { type: 'validation_error', code: 'range_too_long', detail: 'Pick a range of 90 days or less.' }

type DrawerRead = 'detail' | 'failures' | 'calls' | 'previews'

describe('toolDrawerLogic', () => {
    let reads: { read: DrawerRead; key?: string; params: Record<string, string>; signal?: AbortSignal }[]
    let failing: { read: DrawerRead; status: number; body?: Record<string, string> } | null
    let detailFailures: number | null
    let held: Promise<void> | null
    let tracesHeld: Promise<void> | null
    let callTraces: string[]
    let previewsHeld: Promise<void> | null
    let previewReads: string[][]
    let traceCallsReads: { key: string; trace_ids: string[] }[]
    let capture: jest.SpyInstance
    let logic: ReturnType<typeof toolDrawerLogic.build>

    const drawer = (): ReturnType<typeof diagnosticsDrawerLogic.build> => diagnosticsDrawerLogic({ kind: 'tool' })
    const param = (name: string): string | null => new URLSearchParams(router.values.location.search).get(name)
    const readsOf = (read: DrawerRead): Record<string, string>[] =>
        reads.filter((entry) => entry.read === read).map((entry) => entry.params)
    const captured = (event: string): unknown[] =>
        capture.mock.calls.filter(([name]) => name === event).map(([, properties]) => properties)
    const row = (overrides: Partial<ToolListItemApi> = {}): ToolListItemApi =>
        makeToolListItem({ key: NAME_KEY, name: NAME, ...overrides })

    async function mountAt(url: string): Promise<void> {
        router.actions.push(url)
        logic = toolDrawerLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
    }

    beforeEach(() => {
        localStorage.clear()
        reads = []
        failing = null
        detailFailures = 12
        held = null
        tracesHeld = null
        callTraces = ['call-1', 'call-2']
        previewsHeld = null
        previewReads = []
        traceCallsReads = []
        useMocks({
            get: {
                [TOOL_DETAIL_URL]: async ({ request, params }) => {
                    const searchParams = new URL(request.url).searchParams
                    reads.push({ read: 'detail', key: String(params.key), params: Object.fromEntries(searchParams) })
                    await held
                    if (failing?.read === 'detail') {
                        return [failing.status, failing.body ?? { detail: 'failed' }]
                    }
                    const narrower = searchParams.get('date_from') === NARROWER_RANGE
                    return [
                        200,
                        makeToolDetail({
                            key: NAME_KEY,
                            name: NAME,
                            calls: narrower ? 300 : 900,
                            failures: detailFailures,
                        }),
                    ]
                },
                [TRACES_URL]: async ({ request }) => {
                    const searchParams = new URL(request.url).searchParams
                    const read: DrawerRead = searchParams.has('failed_tool') ? 'failures' : 'calls'
                    reads.push({ read, params: Object.fromEntries(searchParams), signal: request.signal })
                    await held
                    await tracesHeld
                    if (failing?.read === read) {
                        return [failing.status, { detail: 'failed' }]
                    }
                    return [200, makeTraceListPage(read === 'failures' ? ['failed-1'] : callTraces)]
                },
            },
            post: {
                [TRACE_CALLS_URL]: async ({ request }: { request: Request }) => {
                    const body: { key: string; trace_ids: string[] } = await request.json()
                    traceCallsReads.push(body)
                    return [
                        200,
                        {
                            items: body.trace_ids.map((traceId) => ({
                                traceId,
                                calls: 3,
                                lastCallAt: '2026-09-07T10:00:00Z',
                                failures: 1,
                                lastFailureAt: '2026-09-07T10:05:00Z',
                            })),
                        },
                    ]
                },
                [TRACE_CELL_URLS.previews]: async ({ request }: { request: Request }) => {
                    const body: TracePageRequestApi = await request.json()
                    previewReads.push(body.trace_ids)
                    await previewsHeld
                    if (failing?.read === 'previews') {
                        return [500, { detail: 'failed' }]
                    }
                    return [200, { items: body.trace_ids.map((id) => makeTracePreview(id)) }]
                },
            },
        })
        initKeaTests()
        capture = jest.spyOn(posthog, 'capture')
    })

    afterEach(() => {
        logic.unmount()
        resumeKeaLoadersErrors()
        jest.restoreAllMocks()
    })

    it('opens a row at once, then reads its detail, five recent failures and five recent calls', async () => {
        await mountAt(LIST_URL)
        const opened = row({ calls: 120 })

        logic.actions.openTool(opened)

        expect(param('tool')).toEqual(NAME_KEY)
        expect(drawer().values.item).toEqual(opened)
        await expectLogic(logic).toFinishAllListeners()
        expect(readsOf('detail')).toEqual([SELECTION])
        expect(reads.find((entry) => entry.read === 'detail')?.key).toEqual(NAME_KEY)
        expect(readsOf('failures')).toEqual([{ ...SELECTION, failed_tool: NAME, limit: '5' }])
        expect(readsOf('calls')).toEqual([{ ...SELECTION, tool: NAME, limit: '5' }])
        expect(drawer().values.item).toMatchObject({ calls: 900 })
        expect(logic.values).toMatchObject({
            showsFailures: true,
            recentFailuresLoad: { status: 'ready' },
            recentCallsLoad: { status: 'ready' },
        })
        expect(logic.values.previews.get('failed-1')).toEqual({ status: 'ready', value: makeTracePreview('failed-1') })
        expect(captured('llma diagnostics entity opened')).toEqual([{ kind: 'tool', trigger: 'row' }])
    })

    it.each([
        ['no result was captured', null],
        ['no captured result failed', 0],
    ])('hides recent failures and makes no failed_tool read when %s', async (_name, failures) => {
        detailFailures = failures
        await mountAt(LIST_URL)

        logic.actions.openTool(row({ failures, failureRate: failures, failureState: 'not_captured' }))
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.showsFailures).toBe(false)
        expect(readsOf('failures')).toEqual([])
        expect(readsOf('calls')).toHaveLength(1)
    })

    it('reads the recent failures of a tool a direct link opens once its detail shows failures', async () => {
        await mountAt(combineUrl(LIST_URL, { tool: NAME_KEY }).url)

        expect(logic.values).toMatchObject({ openName: NAME, showsFailures: true })
        expect(drawer().values.detailLoad).toMatchObject({ status: 'ready' })
        expect(reads.map(({ read }) => read).sort()).toEqual(['calls', 'detail', 'failures'])
        expect(captured('llma diagnostics entity opened')).toEqual([{ kind: 'tool', trigger: 'url' }])
    })

    it('steps through the traces of the section a trace opened from', async () => {
        await mountAt(combineUrl(LIST_URL, { tool: NAME_KEY }).url)
        expect(logic.values.traceRows.map((traceRow) => traceRow.traceId)).toEqual(['call-1', 'call-2'])

        logic.actions.setTraceSection('failures')

        expect(logic.values.traceRows.map((traceRow) => traceRow.traceId)).toEqual(['failed-1'])
        expect(param('trace_section')).toEqual('failures')
    })

    it('keeps the section of an open trace in the URL, so a refresh steps through the same traces', async () => {
        await mountAt(combineUrl(LIST_URL, { tool: NAME_KEY, trace_section: 'failures', trace: 'failed-1' }).url)

        expect(logic.values.traceSection).toEqual('failures')
        expect(logic.values.traceRows.map((traceRow) => traceRow.traceId)).toEqual(['failed-1'])
    })

    it('reads a preview once for a trace both sections show while its first read is in flight', async () => {
        callTraces = ['failed-1', 'call-1']
        let release = (): void => {}
        previewsHeld = new Promise((resolve) => {
            release = resolve
        })
        router.actions.push(combineUrl(LIST_URL, { tool: NAME_KEY }).url)
        logic = toolDrawerLogic()
        logic.mount()
        await waitFor(() => expect(previewReads).toHaveLength(2))

        release()
        await expectLogic(logic).toFinishAllListeners()

        expect(previewReads.flat().sort()).toEqual(['call-1', 'failed-1'])
        expect(logic.values.previews.get('failed-1')).toEqual({ status: 'ready', value: makeTracePreview('failed-1') })
    })

    it('reads again when the range changes, showing loading rather than the values of the range before', async () => {
        await mountAt(combineUrl(LIST_URL, { tool: NAME_KEY }).url)
        let release = (): void => {}
        held = new Promise((resolve) => {
            release = resolve
        })

        shellScopeLogic.actions.setDateRange(NARROWER_RANGE, null)
        await expectLogic(logic).toDispatchActions([drawer().actionTypes.loadEntityDetail, 'loadToolRecentCalls'])

        expect(drawer().values).toMatchObject({ item: null, detailLoad: { status: 'loading' } })
        expect(logic.values).toMatchObject({
            recentFailuresLoad: { status: 'loading' },
            recentCallsLoad: { status: 'loading' },
            traceRows: [],
        })
        release()
        await expectLogic(logic).toFinishAllListeners()
        expect(drawer().values.item).toMatchObject({ calls: 300 })
    })

    it('closes a trace open over one tool when another tool opens', async () => {
        await mountAt(
            combineUrl(LIST_URL, {
                tool: NAME_KEY,
                trace: 'call-1',
                ts: '2026-09-01',
                step: 'step-1',
                trace_section: 'failures',
            }).url
        )

        logic.actions.openTool(makeToolListItem({ key: 'f7e6d5c4b3a29180', name: 'other' }))

        expect([param('tool'), param('trace'), param('ts'), param('step'), param('trace_section')]).toEqual([
            'f7e6d5c4b3a29180',
            null,
            null,
            null,
            null,
        ])
    })

    it('drops the tool and the trace section, and only them, when it closes', async () => {
        await mountAt(combineUrl(LIST_URL, { tool: NAME_KEY, trace_section: 'failures' }).url)

        drawer().actions.close()

        expect([param('tool'), param('trace_section'), param('tool_search')]).toEqual([null, null, 'lookup'])
    })

    it('links to every trace that called the tool in the same selection, without the list view or any search', async () => {
        await mountAt(combineUrl(LIST_URL, { tool: NAME_KEY, view: 'failing', trace_search: 'refund' }).url)

        const { pathname, searchParams } = combineUrl(logic.values.viewAllHref ?? '')

        expect(pathname).toEqual(urls.aiObservabilityTraces())
        expect(searchParams).toEqual({ date_from: '-30d', filter_test_accounts: true, tool: NAME })
    })

    it('shows a tool with no calls in the range as not found, which is no failure and no retry', async () => {
        silenceKeaLoadersErrors()
        failing = { read: 'detail', status: 404 }
        await mountAt(combineUrl(LIST_URL, { tool: NAME_KEY }).url)

        expect(drawer().values).toMatchObject({ item: null, detailLoad: { status: 'not_found' } })
        expect(logic.values.recentCallsLoad).toEqual({ status: 'ready', value: [] })
        expect(readsOf('calls')).toEqual([])
        expect(captured('llma diagnostics read failed')).toEqual([])
        await expectLogic(logic, () => logic.actions.retry()).toFinishAllListeners()
        expect(readsOf('detail')).toHaveLength(1)
    })

    it.each([
        ['failures', () => logic.values.recentFailuresLoad],
        ['calls', () => logic.values.recentCallsLoad],
    ] as const)('shows a failed %s read, reports it, and reads only it again on retry', async (read, shownLoad) => {
        silenceKeaLoadersErrors()
        await mountAt(LIST_URL)
        failing = { read, status: 500 }
        logic.actions.openTool(row())
        await expectLogic(logic).toFinishAllListeners()

        expect(shownLoad()).toEqual({ status: 'error' })
        expect(captured('llma diagnostics read failed')).toEqual([{ kind: 'tool', read: 'recent_traces' }])

        failing = null
        await expectLogic(logic, () => logic.actions.retry()).toFinishAllListeners()

        expect(shownLoad()).toMatchObject({ status: 'ready' })
        expect(readsOf(read)).toHaveLength(2)
        expect(reads).toHaveLength(4)
    })

    it('reads the failed trace previews of both sections again on retry, once for a trace both show', async () => {
        callTraces = ['failed-1', 'call-1']
        failing = { read: 'previews', status: 500 }
        await mountAt(combineUrl(LIST_URL, { tool: NAME_KEY }).url)
        expect(logic.values.previews.get('failed-1')).toEqual({ status: 'error' })
        expect(logic.values.previews.get('call-1')).toEqual({ status: 'error' })
        previewReads = []

        failing = null
        await expectLogic(logic, () => logic.actions.retry()).toFinishAllListeners()

        expect(previewReads.flat().sort()).toEqual(['call-1', 'failed-1'])
        expect(logic.values.previews.get('failed-1')).toEqual({ status: 'ready', value: makeTracePreview('failed-1') })
        expect(logic.values.previews.get('call-1')).toEqual({ status: 'ready', value: makeTracePreview('call-1') })
    })

    it("reads each shown trace's calls of the open tool once, for both sections", async () => {
        callTraces = ['failed-1', 'call-1']

        await mountAt(combineUrl(LIST_URL, { tool: NAME_KEY }).url)

        expect(traceCallsReads.map(({ key }) => key)).toEqual([NAME_KEY, NAME_KEY])
        expect(traceCallsReads.flatMap(({ trace_ids }) => trace_ids).sort()).toEqual(['call-1', 'failed-1'])
        expect(logic.values.traceCalls.get('call-1')).toMatchObject({ status: 'ready', value: { calls: 3 } })
    })

    it('aborts its reads in flight when it closes, and reads no previews afterwards', async () => {
        await mountAt(LIST_URL)
        let release = (): void => {}
        held = new Promise((resolve) => {
            release = resolve
        })
        logic.actions.openTool(row())
        await waitFor(() => expect(readsOf('calls')).toHaveLength(1))

        drawer().actions.close()
        release()
        await expectLogic(logic).toFinishAllListeners()

        expect(previewReads).toEqual([])
        expect(traceCallsReads).toEqual([])
        expect(captured('llma diagnostics read failed')).toEqual([])
    })

    it('drops the recent calls read of a range the server refuses', async () => {
        await mountAt(combineUrl(LIST_URL, { tool: NAME_KEY }).url)
        silenceKeaLoadersErrors()
        failing = { read: 'detail', status: 422, body: RANGE_TOO_LONG }
        let release = (): void => {}
        tracesHeld = new Promise((resolve) => {
            release = resolve
        })

        shellScopeLogic.actions.setDateRange(TOO_LONG_RANGE, null)
        await waitFor(() => expect(drawer().values.rangeTooLong).not.toBeNull())
        release()
        await expectLogic(logic).toFinishAllListeners()

        const refused = reads.filter(({ read, params }) => read !== 'detail' && params.date_from === TOO_LONG_RANGE)
        expect(refused.map(({ read, signal }) => [read, signal?.aborted])).toEqual([['calls', true]])
    })
})
