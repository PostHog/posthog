jest.unmock('lib/utils/concurrencyController')

import { waitFor } from '@testing-library/react'
import { decodeParams } from 'kea-router'

import api from 'lib/api'
import { promiseResolveReject } from 'lib/utils/async'
import type { NotebookVariable } from 'scenes/notebooks/Notebook/notebookVariables'

import { useMocks } from '~/mocks/jest'
import * as queryRunner from '~/queries/query'
import { isHogQLQuery } from '~/queries/schema/node-guards'
import { HogQLQueryResponse, ProductKey } from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'

import * as notebookApi from '../generated/api'
import type { NotebookAppComputeResultApi } from '../generated/api.schemas'
import { emptyAppLayout } from './notebookAppLayout'
import { restorePublishedResults, savedQueryResult } from './notebookAppPublishedResults'
import { notebookAppViewerLogic } from './notebookAppViewerLogic'
import { notebookAppViewLink, restoreAppInputs } from './notebookAppViewLink'

describe('published viewer refreshes', () => {
    beforeEach(() => initKeaTests())
    afterEach(() => jest.restoreAllMocks())

    it('offers single-variable chart filters only for inputs outside editable tables', async () => {
        const names = ['segment', 'target', 'region']
        jest.spyOn(notebookApi, 'notebooksAppReleaseRetrieve').mockResolvedValue({
            revision: 1,
            title: 'Targets',
            markdown: '',
            has_previous: false,
            results_as_of: null,
            published_at: null,
            layout: {
                ...emptyAppLayout(),
                blocks: [
                    {
                        id: 'targets',
                        kind: 'input',
                        tab_id: 'overview',
                        variable: 'segment',
                        input_kind: 'table',
                        table_columns: ['target'],
                    },
                    { id: 'region', kind: 'input', tab_id: 'overview', variable: 'region', input_kind: 'select' },
                ],
            },
            variables: names.map((name) => ({ name, type: 'list', value: ['a', 'b'] })),
        })
        const viewer = notebookAppViewerLogic({ project: '1', shortId: 'targets', sessionId: 'filters' })
        const unmount = viewer.mount()
        try {
            await waitFor(() => expect(viewer.values.chartFilterVariables.map((v) => v.name)).toEqual(['region']))
        } finally {
            unmount()
        }
    })

    it('keeps private calculations in the mounted viewer session when an app tab unmounts', async () => {
        jest.spyOn(notebookApi, 'notebooksAppReleaseRetrieve').mockResolvedValue({
            revision: 2,
            title: 'Forecast',
            markdown: '',
            layout: emptyAppLayout(),
            variables: [],
            has_previous: false,
            results_as_of: null,
            published_at: null,
        })
        const request = promiseResolveReject<NotebookAppComputeResultApi>()
        const compute = jest.spyOn(notebookApi, 'notebooksAppComputeCreate').mockReturnValue(request.promise)
        const first = { project: '1', shortId: 'forecast', sessionId: 'first' }
        const viewer = notebookAppViewerLogic(first)
        const unmountViewer = viewer.mount()
        const tab = notebookAppViewerLogic(first)
        const unmountTab = tab.mount()
        const other = notebookAppViewerLogic({ ...first, sessionId: 'second' })
        const unmountOther = other.mount()
        try {
            await waitFor(() => expect(viewer.values.release?.revision).toEqual(2))
            tab.actions.runPrivateCell('forecast', 'python')
            unmountTab()
            request.resolve({ text: '17' })
            await waitFor(() => expect(viewer.values.privateCells.forecast?.result?.data.text).toEqual('17'))
            expect(notebookAppViewerLogic(first).values.privateCells.forecast.loading).toBe(false)
            expect(other.values.privateCells).toEqual({})
            expect(compute).toHaveBeenCalledTimes(1)
        } finally {
            unmountOther()
            unmountViewer()
        }
    })

    it('applies a list for this viewer and recognizes the published defaults when reselected', async () => {
        const regions = { name: 'regions', type: 'list', value: ['North'] }
        jest.spyOn(notebookApi, 'notebooksAppReleaseRetrieve').mockResolvedValue({
            revision: 2,
            title: 'Regions',
            markdown: '',
            layout: {
                ...emptyAppLayout(),
                blocks: [
                    { id: 'regions', kind: 'input', tab_id: 'overview', variable: 'regions', input_kind: 'select' },
                ],
            },
            variables: [regions],
            has_previous: false,
            results_as_of: null,
            published_at: null,
        })
        const requests: unknown[] = []
        useMocks({
            post: {
                '/api/projects/1/notebooks/report/app_queries/': async ({ request }) => {
                    requests.push(await request.json())
                    return [200, []]
                },
            },
        })
        const viewer = notebookAppViewerLogic({ project: '1', shortId: 'report', sessionId: 'viewer' })
        viewer.mount()
        try {
            await waitFor(() => expect(viewer.values.variables).toEqual([regions]))
            expect(viewer.values.dirty).toBe(false)
            viewer.actions.setAuto(false)
            viewer.actions.changeInput('regions', ['North', 'South'])
            expect(viewer.values.dirty).toBe(true)
            viewer.actions.changeInput('regions', ['North'])
            expect(viewer.values.dirty).toBe(false)
            viewer.actions.changeInput('regions', [])
            viewer.actions.refresh()
            await waitFor(() => expect(viewer.values.results?.variables).toEqual([{ ...regions, value: [] }]))
            expect(requests).toEqual([{ revision: 2, variables: [{ ...regions, value: [] }] }])
        } finally {
            viewer.unmount()
        }
    })

    it('opens a link in the original project and runs only exposed, compatible inputs for the new viewer', async () => {
        const defaults = [
            { name: 'regions', type: 'list', value: ['North'] },
            { name: 'days', type: 'number', value: 7 },
            { name: 'hidden', type: 'boolean', value: true },
        ]
        const url = new URL(
            notebookAppViewLink('42', 'report', 'details', [{ name: 'regions', type: 'list', value: ['R&D', 'A+B'] }])
        )
        expect(url.pathname + url.search).toBe('/project/42/notebooks/report?view=app')
        const { appView } = decodeParams(url.hash, '#')
        expect(appView.tab).toBe('details')
        const inputs = { ...appView.inputs, days: 'old type', hidden: false }
        const viewer = notebookAppViewerLogic({
            project: '42',
            shortId: 'report',
            sessionId: 'linked',
            initialInputs: inputs,
        })
        jest.spyOn(notebookApi, 'notebooksAppReleaseRetrieve').mockResolvedValue({
            revision: 2,
            title: 'Regions',
            markdown: '',
            has_previous: false,
            published_at: null,
            results_as_of: null,
            layout: {
                ...emptyAppLayout(),
                blocks: defaults.slice(0, 2).map(({ name }) => ({
                    id: name,
                    kind: 'input',
                    tab_id: 'overview',
                    variable: name,
                })),
            },
            variables: defaults,
        })
        const plan = jest.spyOn(notebookApi, 'notebooksAppQueriesCreate').mockResolvedValue([])
        viewer.mount()
        try {
            await waitFor(() =>
                expect(viewer.values.results?.variables).toEqual([
                    { ...defaults[0], value: ['R&D', 'A+B'] },
                    defaults[1],
                ])
            )
            expect(plan).toHaveBeenCalledTimes(1)
        } finally {
            viewer.unmount()
        }
    })

    it('keeps identical canvas results stable on input changes but renews them on explicit refresh', async () => {
        const weeks = { name: 'weeks', type: 'number', value: 1 }
        jest.spyOn(notebookApi, 'notebooksAppReleaseRetrieve').mockResolvedValue({
            revision: 1,
            title: 'Weekly totals',
            markdown: '',
            layout: {
                ...emptyAppLayout(),
                blocks: [
                    { id: 'weeks', kind: 'input', tab_id: 'overview', variable: 'weeks' },
                    {
                        id: 'canvas',
                        kind: 'cell',
                        tab_id: 'overview',
                        node_id: 'canvas',
                        display: 'output',
                        canvas_exports: [{ slot: 'totals', source_node_id: 'totals' }],
                    },
                ],
            },
            variables: [weeks],
            has_previous: false,
            results_as_of: null,
            published_at: null,
        })
        jest.spyOn(notebookApi, 'notebooksAppQueriesCreate').mockImplementation(async (_project, _shortId, request) => [
            {
                node_id: 'totals',
                query: `SELECT count() FROM events WHERE timestamp >= now() - INTERVAL ${request.variables[0].value} WEEK`,
                widget_slots: [{ node_id: 'canvas', version_id: 'build', slot: 'totals', run_id: 'published' }],
                matches_defaults: request.variables[0].value === 1,
            },
        ])
        jest.spyOn(queryRunner, 'performQuery').mockResolvedValue({ columns: ['count'], results: [[7]] })
        const viewer = notebookAppViewerLogic({ project: '1', shortId: 'totals', sessionId: 'canvas-refresh' })
        const unmount = viewer.mount()
        try {
            await waitFor(() => expect(viewer.values.results?.outputs.totals.generation).toBe(1))
            viewer.actions.changeInput('weeks', 2)
            await waitFor(() => expect(viewer.values.results?.variables).toEqual([{ ...weeks, value: 2 }]))
            expect(viewer.values.results?.outputs.totals.generation).toBe(1)

            viewer.actions.refresh(true)
            await waitFor(() => expect(viewer.values.results?.outputs.totals.generation).toBe(2))
        } finally {
            unmount()
        }
    })

    it.each(['slow', '__proto__'])('keeps partial results and retries a failed %s source', async (slowId) => {
        const viewer = notebookAppViewerLogic({
            project: '1',
            shortId: 'partial',
            sessionId: 'partial',
            draft: {
                revision: 1,
                title: 'Partial results',
                markdown: '',
                layout: emptyAppLayout(),
                variables: [],
                has_previous: false,
                results_as_of: null,
                published_at: null,
            },
        })
        jest.spyOn(notebookApi, 'notebooksAppDraftQueriesCreate').mockResolvedValue([
            { node_id: 'fast', query: 'SELECT 1', matches_defaults: false },
            { node_id: slowId, query: 'SELECT 2', matches_defaults: false },
        ])
        const slow = promiseResolveReject<HogQLQueryResponse>()
        const query = jest
            .spyOn(queryRunner, 'performQuery')
            .mockImplementation((request) =>
                isHogQLQuery(request) && request.query === 'SELECT 2'
                    ? slow.promise
                    : Promise.resolve({ columns: ['value'], results: [[1]] })
            )
        const unmount = viewer.mount()
        try {
            await waitFor(() => expect(viewer.values.release).toBeTruthy())
            viewer.actions.refresh()
            await waitFor(() => expect(viewer.values.results?.outputs.fast.result.results).toEqual([[1]]))
            expect(viewer.values.resultsLoading).toBe(true)
            slow.reject(new Error('Source unavailable'))
            await waitFor(() => expect(viewer.values.resultsLoading).toBe(false))
            expect(viewer.values.queryStates[slowId]).toMatchObject({ loading: false, error: 'Source unavailable' })
            expect(viewer.values.refreshFailed).toBe(true)
            expect(viewer.values.results?.outputs.fast.result.results).toEqual([[1]])
            query.mockResolvedValue({ columns: ['value'], results: [[2]] })
            viewer.actions.refresh()
            await waitFor(() => expect(viewer.values.results?.outputs[slowId].result.results).toEqual([[2]]))
            expect(viewer.values.results?.outputs.fast.result.results).toEqual([[1]])
            expect(viewer.values.refreshFailed).toBe(false)
        } finally {
            unmount()
        }
    })

    it('reruns a cached failed source when a retry is superseded', async () => {
        const viewer = notebookAppViewerLogic({
            project: '1',
            shortId: 'retry',
            sessionId: 'retry',
            draft: {
                revision: 1,
                title: 'Retry',
                markdown: '',
                layout: emptyAppLayout(),
                variables: [],
                has_previous: false,
                results_as_of: null,
                published_at: null,
            },
        })
        jest.spyOn(notebookApi, 'notebooksAppDraftQueriesCreate').mockResolvedValue([
            { node_id: 'total', query: 'SELECT 1', matches_defaults: false },
        ])
        const result = (value: number): HogQLQueryResponse => ({ columns: ['value'], results: [[value]] })
        const query = jest.spyOn(queryRunner, 'performQuery').mockResolvedValue(result(1))
        const held = promiseResolveReject<HogQLQueryResponse>()
        const unmount = viewer.mount()
        try {
            await waitFor(() => expect(viewer.values.release).toBeTruthy())
            viewer.actions.refresh()
            await waitFor(() => expect(viewer.values.results?.outputs.total.result.results).toEqual([[1]]))
            await waitFor(() => expect(viewer.values.resultsLoading).toBe(false))
            query.mockRejectedValueOnce(new Error('Source unavailable'))
            viewer.actions.refresh(true)
            await waitFor(() => expect(viewer.values.refreshFailed).toBe(true))
            await waitFor(() => expect(viewer.values.resultsLoading).toBe(false))
            query.mockImplementationOnce(() => held.promise)
            viewer.actions.refresh()
            await waitFor(() => expect(query).toHaveBeenCalledTimes(3))
            query.mockResolvedValue(result(2))
            viewer.actions.refresh()
            await waitFor(() => expect(viewer.values.results?.outputs.total.result.results).toEqual([[2]]))
            expect(viewer.values.refreshFailed).toBe(false)
        } finally {
            held.resolve(result(3))
            unmount()
        }
    })

    it('ignores a superseded query even if the request completes after cancellation', async () => {
        const viewer = notebookAppViewerLogic({
            project: '1',
            shortId: 'race',
            sessionId: 'race',
            draft: {
                revision: 1,
                title: 'Latest results',
                markdown: '',
                layout: emptyAppLayout(),
                variables: [],
                has_previous: false,
                results_as_of: null,
                published_at: null,
            },
        })
        jest.spyOn(notebookApi, 'notebooksAppDraftQueriesCreate').mockResolvedValue([
            { node_id: 'value', query: 'SELECT 1', matches_defaults: false },
        ])
        jest.spyOn(api, 'cancelQuery').mockResolvedValue(undefined)
        const old = promiseResolveReject<HogQLQueryResponse>()
        jest.spyOn(queryRunner, 'performQuery')
            .mockReturnValueOnce(old.promise)
            .mockResolvedValue({ columns: ['value'], results: [[2]] })
        const unmount = viewer.mount()
        try {
            await waitFor(() => expect(viewer.values.release).toBeTruthy())
            viewer.actions.refresh(true)
            await waitFor(() => expect(viewer.values.queryStates.value?.loading).toBe(true))
            viewer.actions.refresh(true)
            await waitFor(() => expect(viewer.values.results?.outputs.value.result.results).toEqual([[2]]))
            old.resolve({ columns: ['value'], results: [[1]] })
            await old.promise
            expect(viewer.values.results?.outputs.value.result.results).toEqual([[2]])
        } finally {
            unmount()
        }
    })

    it('bounds simultaneous queries, delivers each result, and cancels only the superseded viewer queries', async () => {
        const plans = Array.from({ length: 6 }, (_, i) => ({
            node_id: String(i),
            query: 'SELECT ' + i,
            widget_slots:
                i === 0 ? [{ node_id: 'card', version_id: 'build', slot: 'source', run_id: 'published' }] : [],
            matches_defaults: false,
        }))
        jest.spyOn(notebookApi, 'notebooksAppReleaseRetrieve').mockResolvedValue({
            revision: 1,
            title: 'Viewer test',
            markdown: '',
            layout: {
                ...emptyAppLayout(),
                blocks: [{ id: 'weeks', kind: 'input', tab_id: 'overview', variable: 'weeks', width: 3 }],
            },
            variables: [{ name: 'weeks', type: 'number', value: 6 }],
            has_previous: false,
            results_as_of: null,
            published_at: null,
        })
        jest.spyOn(notebookApi, 'notebooksAppQueriesCreate').mockResolvedValue(plans)
        const pending = new Map<string, { signal: AbortSignal; finish: () => void }>()
        jest.spyOn(queryRunner, 'performQuery').mockImplementation((query, options, _refresh, id) => {
            expect(query.tags?.productKey).toBe(ProductKey.NOTEBOOKS)
            if (isHogQLQuery(query)) {
                const widget = query.query === 'SELECT 0'
                expect(query.limit).toBe(widget ? 5000 : undefined)
                if (widget) {
                    expect(options?.parseJSON?.('{"results":[[9007199254740993]]}')).toEqual({
                        results: [['9007199254740993']],
                    })
                }
            }
            const { promise, resolve, reject } = promiseResolveReject<HogQLQueryResponse>()
            pending.set(id!, { signal: options!.signal!, finish: () => resolve({ columns: ['n'], results: [[1]] }) })
            options!.signal!.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), {
                once: true,
            })
            return promise
        })
        const cancel = jest.spyOn(api, 'cancelQuery').mockResolvedValue(undefined)
        const viewer = { project: '1', shortId: 'shared' }
        const first = notebookAppViewerLogic({ ...viewer, sessionId: 'first' })
        const second = notebookAppViewerLogic({ ...viewer, sessionId: 'second' })
        first.mount()
        second.mount()
        try {
            await waitFor(() => expect(second.values.release).toBeTruthy())
            first.actions.refresh(true)
            await waitFor(() => expect(pending.size).toBe(4))
            const firstDone = Array.from(pending.keys())[0]
            pending.get(firstDone)!.finish()
            await waitFor(() => expect(pending.size).toBe(5))
            expect(first.values.results?.outputs['0'].result.results).toEqual([[1]])
            expect(first.values.queryStates['0']).toMatchObject({ loading: false })
            expect(first.values.queryStates['1']).toMatchObject({ loading: true, widgetSlots: plans[1].widget_slots })
            expect(first.values.resultsLoading).toBe(true)
            expect(first.values.dirty).toBe(false)
            expect(first.values.nativeOutputIds).toEqual(plans.map((plan) => plan.node_id))
            const firstRunning = Array.from(pending.keys()).slice(1)
            second.actions.refresh(true)
            await waitFor(() => expect(pending.size).toBe(9))
            const secondRunning = Array.from(pending.keys()).slice(5)
            first.actions.refresh(true)
            await waitFor(() => expect(cancel).toHaveBeenCalledTimes(4))
            expect(cancel.mock.calls.map(([id]) => id).sort()).toEqual(firstRunning.sort())
            const secondSignal = pending.get(secondRunning[0])!.signal
            for (const id of secondRunning) {
                pending.get(id)!.finish()
            }
            const secondRequests = (): { signal: AbortSignal; finish: () => void }[] =>
                Array.from(pending.values()).filter((request) => request.signal === secondSignal)
            await waitFor(() => expect(secondRequests()).toHaveLength(6))
            expect(Object.keys(second.values.results?.outputs ?? {})).toHaveLength(4)
            expect(second.values.resultsLoading).toBe(true)
            for (const request of secondRequests().slice(4)) {
                request.finish()
            }
            await waitFor(() => expect(Object.keys(second.values.results?.outputs ?? {})).toHaveLength(6))
            expect(second.values.nativeOutputIds).toEqual(Object.keys(second.values.results?.outputs ?? {}))
            await waitFor(() => expect(pending.size).toBe(15))
        } finally {
            first.unmount()
            second.unmount()
        }
        expect(cancel.mock.calls).toHaveLength(8)
        expect(cancel.mock.calls.every(([id, project]) => id !== Array.from(pending.keys())[0] && project === 1)).toBe(
            true
        )
    })
})

it('restores the pinned run for connected SQL and distinguishes complete, partial and unauthorized results', async () => {
    const columns = ['n']
    const rows = Array.from({ length: 7 }, (_, i) => [i])
    const result = { status: 'ok', columns, first_page: rows.slice(0, 5), row_count: 7, has_more: true }
    const run = jest.spyOn(notebookApi, 'notebooksSqlV2RunsRetrieve')
    const viewer = { project: '1', shortId: 'report', sessionId: 'viewer' }
    const runId = '00000000-0000-4000-8000-000000000061'
    const attrs = { runId, connectionId: 'external', result: { ...result, previewOnly: true } }
    const release = {
        revision: 1,
        title: 'Saved SQL',
        markdown: `<SQLV2 nodeId="counts" runId="${runId}" connectionId="external" code="select 1" />`,
        layout: {
            ...emptyAppLayout(),
            blocks: [{ id: 'output', tab_id: 'overview', kind: 'cell' as const, node_id: 'counts' }],
        },
        variables: [],
        has_previous: false,
        results_as_of: null,
        published_at: null,
    }
    const controller = new AbortController()
    const read = async (): Promise<ReturnType<typeof savedQueryResult>> =>
        savedQueryResult(attrs, (await restorePublishedResults(viewer, release, controller)).counts)
    try {
        expect(savedQueryResult(attrs)).toBe('loading')
        run.mockResolvedValueOnce({ status: 'done', result, rows })
        expect(await read()).toMatchObject({ rows: 'complete', result: { results: rows } })
        expect(run).toHaveBeenCalledWith('1', 'report', runId, { node_id: 'counts' }, { signal: controller.signal })
        run.mockResolvedValueOnce({ status: 'done', result })
        expect(await read()).toMatchObject({ rows: 'partial', result: { results: rows.slice(0, 5) } })
        run.mockResolvedValueOnce({ status: 'done', result, rows: Array.from({ length: 300 }, (_, i) => [i]) })
        expect(await read()).toMatchObject({ rows: 'capped' })
        run.mockRejectedValueOnce(new Error('Permission denied'))
        expect(await read()).toBe('unavailable')
    } finally {
        run.mockRestore()
    }
})

it('restores compatible published input values at the same character and calendar bounds as the API', () => {
    const variables: NotebookVariable[] = [
        { name: 'names', type: 'list', value: [] },
        { name: 'start', type: 'date', value: null },
        { name: 'limit', type: 'number', value: 5 },
        { name: 'region', type: 'string', value: 'north' },
    ]
    const blocks = variables.map(({ name }) => ({
        id: name,
        kind: 'input' as const,
        variable: name,
        tab_id: 'overview',
        ...(name === 'limit' && { input_kind: 'slider' as const, min: 1, max: 9, step: 2 }),
        ...(name === 'region' && { input_kind: 'select' as const, options: ['north', 'south'] }),
    }))
    const names = ['🦔'.repeat(600), 'a'.repeat(400)]
    const inputs = { names, start: '2024-02-29 09:30:00Z', limit: 7, region: 'south' }
    expect(restoreAppInputs(variables, inputs, blocks).map((v) => v.value)).toEqual(Object.values(inputs))
    expect(
        restoreAppInputs(
            variables,
            { names: [...names, 'x'], start: '2026-02-30', limit: 6, region: 'unknown' },
            blocks
        )
    ).toEqual(variables)
})
