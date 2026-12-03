import { combineUrl, router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { urls } from 'scenes/urls'

import { resumeKeaLoadersErrors, silenceKeaLoadersErrors } from '~/initKea'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type {
    ErrorGroupDetailApi,
    ErrorListItemApi,
    ToolGroupDetailApi,
    ToolListItemApi,
} from '../../generated/api.schemas'
import { makeErrorListItem } from '../errors/testFixtures'
import { TOOL_DETAIL_URL, makeToolDetail, makeToolListItem } from '../tools/testFixtures'
import { diagnosticsDrawerLogic } from './diagnosticsDrawerLogic'

// A key as the server hands it out: 16 lowercase hex digits of a hash of the message or name.
const KEY = '5f0c1e2d3b4a6978'
const SELECTION = { date_from: '-30d', filter_test_accounts: 'true' }
const RANGE_TOO_LONG = { type: 'validation_error', code: 'range_too_long', detail: 'Pick a range of 90 days or less.' }

interface KindCase {
    listPath: string
    detailUrl: string
    searchParam: string
    row: (count: number) => ErrorListItemApi | ToolListItemApi
    detail: (count: number) => ErrorGroupDetailApi | ToolGroupDetailApi
}

const KINDS: Record<'error' | 'tool', KindCase> = {
    error: {
        listPath: urls.aiObservabilityErrors(),
        detailUrl: '/api/projects/:team_id/ai_observability/errors/:key/',
        searchParam: 'error_search',
        row: (occurrences) => makeErrorListItem({ key: KEY, occurrences }),
        detail: (occurrences) => ({
            item: makeErrorListItem({ key: KEY, occurrences }),
            bucketStarts: ['2026-09-01T00:00:00Z'],
            lastBucketPartial: false,
            previousSeries: [3],
        }),
    },
    tool: {
        listPath: urls.aiObservabilityTools(),
        detailUrl: TOOL_DETAIL_URL,
        searchParam: 'tool_search',
        row: (calls) => makeToolListItem({ key: KEY, calls }),
        detail: (calls) => makeToolDetail({ key: KEY, calls }),
    },
}

describe('diagnosticsDrawerLogic', () => {
    describe.each(['error', 'tool'] as const)('for the %s drawer', (kind) => {
        const { listPath, detailUrl, searchParam, row, detail } = KINDS[kind]
        const listUrl = combineUrl(listPath, { ...SELECTION, [searchParam]: 'timeout' }).url
        const openUrl = combineUrl(listUrl, { [kind]: KEY }).url

        let detailReads: { key: string; params: Record<string, string> }[]
        let failing: { status: number; body: Record<string, string> } | null
        let held: Promise<void> | null
        let capture: jest.SpyInstance
        let toastError: jest.SpyInstance
        let captureException: jest.SpyInstance
        let logic: ReturnType<typeof diagnosticsDrawerLogic.build>

        const param = (name: string): string | null => new URLSearchParams(router.values.location.search).get(name)
        const captured = (event: string): unknown[] =>
            capture.mock.calls.filter(([name]) => name === event).map(([, properties]) => properties)

        async function mountAt(url: string): Promise<void> {
            router.actions.push(url)
            logic = diagnosticsDrawerLogic({ kind })
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()
        }

        function holdReads(): () => void {
            let release = (): void => {}
            held = new Promise((resolve) => {
                release = resolve
            })
            return release
        }

        beforeEach(() => {
            localStorage.clear()
            detailReads = []
            failing = null
            held = null
            useMocks({
                get: {
                    [detailUrl]: async ({ request, params }) => {
                        const searchParams = new URL(request.url).searchParams
                        detailReads.push({ key: String(params.key), params: Object.fromEntries(searchParams) })
                        await held
                        return failing ? [failing.status, failing.body] : [200, detail(640)]
                    },
                },
            })
            initKeaTests()
            capture = jest.spyOn(posthog, 'capture')
            toastError = jest.spyOn(lemonToast, 'error')
            captureException = jest.spyOn(posthog, 'captureException')
        })

        afterEach(() => {
            logic.unmount()
            resumeKeaLoadersErrors()
            jest.restoreAllMocks()
        })

        it('opens a row with its seed and reads its detail by key', async () => {
            await mountAt(listUrl)
            const opened = row(10)

            logic.actions.open(opened)

            expect(param(kind)).toEqual(KEY)
            expect(logic.values.item).toEqual(opened)
            await expectLogic(logic).toFinishAllListeners()
            expect(detailReads).toEqual([{ key: KEY, params: SELECTION }])
            expect(logic.values.item).toEqual(detail(640).item)
            expect(logic.values.detailLoad).toEqual({ status: 'ready', value: detail(640) })
            expect(captured('llma diagnostics entity opened')).toEqual([{ kind, trigger: 'row' }])
        })

        it('reads the detail of a direct link and tracks it as opened from the url', async () => {
            await mountAt(openUrl)

            expect(detailReads).toEqual([{ key: KEY, params: SELECTION }])
            expect(logic.values.detailLoad).toEqual({ status: 'ready', value: detail(640) })
            expect(captured('llma diagnostics entity opened')).toEqual([{ kind, trigger: 'url' }])
        })

        it('a reopened row shows its seed, not the previous detail, until the new detail lands', async () => {
            await mountAt(listUrl)
            logic.actions.open(row(10))
            await expectLogic(logic).toFinishAllListeners()
            logic.actions.close()
            const release = holdReads()

            logic.actions.open(row(24))

            expect(logic.values.item).toEqual(row(24))
            expect(logic.values.detailLoad).toEqual({ status: 'loading' })
            release()
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.item).toEqual(detail(640).item)
        })

        it('a 422 range_too_long detail read shows range too long and is not tracked as a failure', async () => {
            silenceKeaLoadersErrors()
            failing = { status: 422, body: RANGE_TOO_LONG }
            await mountAt(openUrl)

            expect(logic.values.detailLoad).toEqual({ status: 'range_too_long', detail: RANGE_TOO_LONG.detail })
            expect(captured('llma diagnostics read failed')).toEqual([])
            expect(toastError).not.toHaveBeenCalled()
            await expectLogic(logic, () => logic.actions.retry()).toFinishAllListeners()
            expect(detailReads).toHaveLength(1)
        })

        it('a failed detail read is tracked and retried', async () => {
            silenceKeaLoadersErrors()
            failing = { status: 500, body: { detail: 'failed' } }
            await mountAt(openUrl)

            expect(logic.values.detailLoad).toEqual({ status: 'error' })
            expect(captured('llma diagnostics read failed')).toEqual([{ kind, read: 'detail' }])
            expect(toastError).not.toHaveBeenCalled()

            failing = null
            await expectLogic(logic, () => logic.actions.retry()).toFinishAllListeners()

            expect(logic.values.detailLoad).toEqual({ status: 'ready', value: detail(640) })
            expect(detailReads).toHaveLength(2)
        })

        it('a 404 detail read shows not found, which is no failure to toast or report', async () => {
            silenceKeaLoadersErrors()
            failing = { status: 404, body: { detail: 'Not found.' } }
            await mountAt(openUrl)

            expect(logic.values.detailLoad).toEqual({ status: 'not_found' })
            expect(captured('llma diagnostics read failed')).toEqual([])
            expect(toastError).not.toHaveBeenCalled()
            expect(captureException).not.toHaveBeenCalled()
        })

        it('closing drops only its own param', async () => {
            await mountAt(openUrl)

            logic.actions.close()

            expect(param(kind)).toBeNull()
            expect(param(searchParam)).toEqual('timeout')
            expect(logic.values.openKey).toBeNull()
        })

        it.each(['../../../../users/@me', 'a/b', 'a%2Fb', 'key==', 'VGltZW91dA', '5F0C1E2D3B4A6978'])(
            'an invalid key reads nothing: %s',
            async (value) => {
                await mountAt(combineUrl(listUrl, { [kind]: value }).url)

                expect(logic.values.openKey).toBeNull()
                expect(detailReads).toEqual([])
            }
        )
    })
})
