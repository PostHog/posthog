import { RenderResult, cleanup, fireEvent, render, waitFor } from '@testing-library/react'
import { combineUrl, router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { filterTestAccountsDefaultsLogic } from 'scenes/settings/environment/filterTestAccountDefaultsLogic'
import { urls } from 'scenes/urls'

import { resumeKeaLoadersErrors, silenceKeaLoadersErrors } from '~/initKea'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { TraceListApi } from '../../generated/api.schemas'
import { PERSON_URL, makePersonListItem } from '../people/testFixtures'
import { traceDrawerLogic } from '../trace/traceDrawerLogic'
import type { TraceListRow } from '../trace/traceListRows'
import { traceReviewChangesLogic } from '../trace/traceReviewChangesLogic'
import {
    TRACE_CELL_URLS,
    makeTraceListItem,
    makeTraceListPage,
    makeTracePersonItem,
    makeTracePreview,
    traceCellsMocks,
} from './testFixtures'
import { TracesListHost } from './TracesListHost'
import { tracesListLogic } from './tracesListLogic'

const TRACES_URL = '/api/projects/:team_id/ai_observability/traces/'
const LIST_PATH = urls.aiObservabilityTraces()
const SEARCH_FLAG = FEATURE_FLAGS.LLM_OBSERVABILITY_TRACE_SEARCH
const FIRST_PAGE_PARAMS = { date_from: '-24h', filter_test_accounts: 'false', limit: '50' }
const PAGE: TraceListApi = {
    items: [
        makeTraceListItem({ id: 'trace-a', name: 'answer-billing-question' }),
        makeTraceListItem({ id: 'trace-b', name: 'summarize-ticket' }),
    ],
    counts: { total: 2, errors: 1, feedback: 3, slow: 4, needsReview: 9 },
    nextCursor: null,
    slowAfterMs: 10000,
}

type Answer = [number, TraceListApi | { detail: string }]

function attr(view: RenderResult, name: string): HTMLElement {
    const element = view.container.querySelector<HTMLElement>(`[data-attr="${name}"]`)
    if (!element) {
        throw new Error(`expected ${name} to render`)
    }
    return element
}

describe('TracesListHost', () => {
    let requests: Record<string, string>[] = []
    let answer: Answer

    beforeEach(() => {
        requests = []
        answer = [200, PAGE]
        useMocks({
            get: {
                [TRACES_URL]: ({ request }) => {
                    requests.push(Object.fromEntries(new URL(request.url).searchParams))
                    return answer
                },
                [PERSON_URL]: () => [404, { detail: 'Person not found in this range.' }],
            },
            post: traceCellsMocks(),
        })
        initKeaTests()
        localStorage.clear()
    })

    afterEach(() => {
        cleanup()
        resumeKeaLoadersErrors()
    })

    function renderHost({ flags = [], url = LIST_PATH }: { flags?: string[]; url?: string } = {}): RenderResult {
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags(flags, Object.fromEntries(flags.map((flag) => [flag, true])))
        router.actions.push(url)
        return render(<TracesListHost />)
    }

    async function settled(): Promise<void> {
        await expectLogic(tracesListLogic()).toFinishAllListeners()
    }

    function drawerRows(): TraceListRow[] {
        return traceDrawerLogic({ listId: 'traces' }).values.rows
    }

    function held(): { answered: Promise<void>; release: () => void } {
        let release = (): void => {}
        const answered = new Promise<void>((resolve) => {
            release = resolve
        })
        return { answered, release }
    }

    it('shows the rows of the first page, the counts on the chips and the previews', async () => {
        const view = renderHost()
        await view.findByText('summarize-ticket')

        expect(view.getByText('answer-billing-question')).toBeTruthy()
        expect(attr(view, 'ai-observability-traces-list-quick-filter-errors').textContent).toBe('Errors1')
        expect(attr(view, 'ai-observability-traces-list-quick-filter-feedback').textContent).toBe('User feedback3')
        expect(await view.findAllByText(makeTracePreview('trace-a').input ?? '')).toHaveLength(2)
        expect(requests).toEqual([FIRST_PAGE_PARAMS])
    })

    it('renders the slow and needs review chips with their counts', async () => {
        const view = renderHost()
        await view.findByText('summarize-ticket')

        expect(attr(view, 'ai-observability-traces-list-quick-filter-slow').textContent).toBe('Slow4')
        expect(attr(view, 'ai-observability-traces-list-quick-filter-needs_review').textContent).toBe('Needs review9')
    })

    it.each([
        ['slow', 'Traces that took 10s or longer'],
        ['needs_review', 'Traces that errored or took 10s or longer and have not been reviewed'],
    ])('the %s chip says what it holds, with the threshold the server sent', async (chipId, tooltip) => {
        const host = renderHost()
        await host.findByText('summarize-ticket')

        const chip = attr(host, `ai-observability-traces-list-quick-filter-${chipId}`)
        fireEvent.pointerEnter(chip, { pointerType: 'mouse' })
        fireEvent.mouseEnter(chip)
        fireEvent.pointerMove(chip, { pointerType: 'mouse' })
        fireEvent.mouseMove(chip)

        expect(await host.findByText(tooltip)).toBeTruthy()
    })

    it('opens a clicked row in the drawer without reloading the list or moving its full page link', async () => {
        const view = renderHost()
        const link = (await view.findByText('summarize-ticket')).closest('a')
        const row = link?.closest('tr')
        if (!link || !row) {
            throw new Error('expected the trace to render as a link in a row')
        }
        const href = link.getAttribute('href') ?? ''

        fireEvent.click(row.querySelectorAll('td')[0])
        await settled()

        expect(router.values.location.pathname).toContain(LIST_PATH)
        expect(router.values.searchParams).toMatchObject({ trace: 'trace-b', ts: '2026-09-01T10:15:00Z' })
        expect(requests).toHaveLength(1)
        expect(combineUrl(href).pathname).toContain(urls.aiObservabilityTrace('trace-b'))
        expect(combineUrl(href).searchParams).toEqual({
            timestamp: '2026-09-01T10:15:00Z',
            back_to: 'traces',
            back_url: LIST_PATH,
        })
        expect(link.getAttribute('href')).toBe(href)
    })

    it('keeps the drawer on its place and its previous and next when a review is saved under it', async () => {
        renderHost({ url: `${LIST_PATH}?view=needs_review&trace=trace-a&ts=2026-09-01T10:15:00Z` })
        await waitFor(() => expect(drawerRows().map((row) => row.traceId)).toEqual(['trace-a', 'trace-b']))
        answer = [
            200,
            makeTraceListPage(['trace-b'], { counts: { total: 2, errors: 1, feedback: 3, slow: 4, needsReview: 8 } }),
        ]

        traceReviewChangesLogic.actions.reviewChanged('trace-a')
        await settled()

        const drawer = traceDrawerLogic({ listId: 'traces' })
        expect(drawer.values.position).toEqual({ index: 0, total: 2 })
        expect(tracesListLogic().values.counts?.needsReview).toBe(8)
        drawer.actions.stepTo('next')
        expect(router.values.searchParams.trace).toBe('trace-b')
    })

    it("hands the drawer the server's default step, and none when the server sends null", async () => {
        const items = [
            makeTraceListItem({ id: 'trace-a', defaultNodeId: 'gen-a' }),
            makeTraceListItem({ id: 'trace-b', defaultNodeId: null, totalsPartial: true }),
        ]
        answer = [200, makeTraceListPage([], { items })]
        renderHost()

        await waitFor(() =>
            expect(
                drawerRows().map(({ traceId, timestamp, stepId, overview, defaultStepId }) => ({
                    traceId,
                    timestamp,
                    stepId,
                    overview,
                    defaultStepId,
                }))
            ).toEqual([
                {
                    traceId: 'trace-a',
                    timestamp: items[0].createdAt,
                    stepId: null,
                    overview: items[0],
                    defaultStepId: 'gen-a',
                },
                {
                    traceId: 'trace-b',
                    timestamp: items[1].createdAt,
                    stepId: null,
                    overview: items[1],
                    defaultStepId: undefined,
                },
            ])
        )
    })

    it('hands the drawer the person once the person cell has filled, and none while it loads', async () => {
        const people = held()
        useMocks({
            post: {
                [TRACE_CELL_URLS.people]: async () => {
                    await people.answered
                    return [
                        200,
                        {
                            items: [makeTracePersonItem('trace-a'), makeTracePersonItem('trace-b', { person: null })],
                        },
                    ]
                },
            },
        })
        renderHost()
        await waitFor(() => expect(drawerRows().map((row) => row.traceId)).toEqual(['trace-a', 'trace-b']))

        expect(drawerRows().map((row) => row.person)).toEqual([undefined, undefined])

        people.release()
        await waitFor(() =>
            expect(drawerRows().map((row) => row.person)).toEqual([makeTracePersonItem('trace-a').person, undefined])
        )
    })

    it('reads the errors view from the errors chip', async () => {
        const view = renderHost()
        await view.findByText('summarize-ticket')

        fireEvent.click(attr(view, 'ai-observability-traces-list-quick-filter-errors'))
        await waitFor(() => expect(requests).toHaveLength(2))

        expect(router.values.searchParams.view).toBe('errors')
        expect(requests[1]).toEqual({ ...FIRST_PAGE_PARAMS, view: 'errors' })
    })

    it('toggling needs review writes view=needs_review to the URL', async () => {
        const view = renderHost()
        await view.findByText('summarize-ticket')

        fireEvent.click(attr(view, 'ai-observability-traces-list-quick-filter-needs_review'))
        await waitFor(() => expect(requests).toHaveLength(2))

        expect(router.values.searchParams.view).toBe('needs_review')
        expect(requests[1]).toEqual({ ...FIRST_PAGE_PARAMS, view: 'needs_review' })
    })

    it.each([
        ['person', '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b', 'Person:2e3f4a5b'],
        ['error', 'Invalid API key for jane@example.com', 'Error:Invalid API key for jane@example.com'],
    ])('shows the %s scope from the url as a masked chip that clears it', async (kind, value, text) => {
        const view = renderHost({ url: `${LIST_PATH}?${kind}=${encodeURIComponent(value)}&view=errors` })
        await view.findByText('summarize-ticket')

        expect(attr(view, 'list-scope-chip').textContent).toBe(text)
        expect(view.getByTitle(value).className).toContain('ph-no-capture')
        fireEvent.click(attr(view, 'list-scope-chip-clear'))
        await waitFor(() => expect(requests).toHaveLength(2))

        expect(view.container.querySelector('[data-attr="list-scope-chip"]')).toBeNull()
        expect(router.values.searchParams).toEqual({ view: 'errors' })
        expect(requests[1]).toEqual({ ...FIRST_PAGE_PARAMS, view: 'errors' })
    })

    it("names the person scope by the person's label once the person is read", async () => {
        const personId = '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b'
        useMocks({
            get: {
                [PERSON_URL]: () => [
                    200,
                    makePersonListItem({
                        id: personId,
                        person: { distinctId: 'ana@example.com', label: 'Ana Example' },
                    }),
                ],
            },
        })
        const view = renderHost({ url: `${LIST_PATH}?person=${personId}` })

        await waitFor(() => expect(attr(view, 'list-scope-chip').textContent).toBe('Person:Ana Example'))
    })

    it('shows what is being typed in the search box while the list still reads the applied search', async () => {
        const view = renderHost({ flags: [SEARCH_FLAG] })
        await view.findByText('summarize-ticket')
        const box = view.getByPlaceholderText('Search inputs and outputs')

        fireEvent.change(box, { target: { value: 'refund' } })

        expect(box.getAttribute('value')).toBe('refund')
        expect(requests).toEqual([FIRST_PAGE_PARAMS])
    })

    it('hides the search box with the search flag off', async () => {
        const view = renderHost({ url: `${LIST_PATH}?trace_search=refund` })
        await view.findByText('summarize-ticket')

        expect(view.queryByPlaceholderText('Search inputs and outputs')).toBeNull()
        expect(requests).toEqual([FIRST_PAGE_PARAMS])
    })

    it.each([
        ['the browser default when the person has not chosen', true, '', true],
        ['no filtering when neither is on', false, '', false],
        ["the person's choice over the browser default", true, '?filter_test_accounts=false', false],
        ["the person's choice when the browser default is off", false, '?filter_test_accounts=true', true],
    ])('shows and sends %s', async (_name, browserDefault, query, filtered) => {
        filterTestAccountsDefaultsLogic.mount()
        filterTestAccountsDefaultsLogic.actions.setLocalDefault(browserDefault)

        const view = renderHost({ url: `${LIST_PATH}${query}` })
        await view.findByText('summarize-ticket')

        expect(requests).toEqual([{ ...FIRST_PAGE_PARAMS, filter_test_accounts: String(filtered) }])
        expect(view.container.querySelector('#test-account-filter')?.getAttribute('aria-checked')).toBe(
            String(filtered)
        )
    })

    it('turns test account filtering off with the other filters when clearing them, even when the default is on', async () => {
        filterTestAccountsDefaultsLogic.mount()
        filterTestAccountsDefaultsLogic.actions.setLocalDefault(true)
        answer = [200, makeTraceListPage([])]
        const view = renderHost({ url: `${LIST_PATH}?view=errors` })

        fireEvent.click(await view.findByText('Clear filters'))
        await waitFor(() => expect(requests.at(-1)).toEqual({ ...FIRST_PAGE_PARAMS, filter_test_accounts: 'false' }))

        expect(tracesListLogic().values.filterTestAccounts).toBe(false)
    })

    it.each<[string, Answer, string, string, string]>([
        [
            'empty',
            [200, makeTraceListPage([])],
            '',
            'No traces in this date range',
            'Pick a wider date range to see older traces.',
        ],
        ['filtered empty', [200, makeTraceListPage([])], '?view=errors', 'No traces match', 'Clear filters'],
        ['error', [500, { detail: 'Something broke.' }], '', 'Could not load traces', 'Retry'],
    ])('shows the %s state', async (_name, reply, query, title, detail) => {
        silenceKeaLoadersErrors()
        answer = reply

        const view = renderHost({ url: `${LIST_PATH}${query}` })

        expect(await view.findByText(title)).toBeTruthy()
        expect(view.getByText(detail)).toBeTruthy()
    })
})
