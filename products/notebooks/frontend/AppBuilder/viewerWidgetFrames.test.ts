import type { NotebookVariable } from 'scenes/notebooks/Notebook/notebookVariables'

import type { NotebookAppReleaseApi, WidgetFrameApi } from '../generated/api.schemas'
import type { ViewerOutput } from './notebookAppViewerLogic'
import {
    parseWidgetQueryResponse,
    viewerCanvasInputs,
    viewerWidgetFrames,
    viewerWidgetPage,
    viewerWidgetSession,
} from './viewerWidgetFrames'

const output: ViewerOutput = {
    query: 'SELECT value FROM weekly',
    result: { columns: ['value'], types: [['value', 'String']], results: [['first'], ['second']] },
    generation: 1,
    widgetSlots: [{ node_id: 'card', version_id: 'active', slot: 'records', run_id: 'pinned' }],
}
const authorized: WidgetFrameApi = {
    sourceNodeId: 'weekly',
    name: 'records',
    runId: 'pinned',
    columns: [{ name: 'value', type: 'String' }],
    rows: [['saved']],
    includedRowCount: 1,
    totalRowCount: 1,
    truncated: false,
    nextOffset: null,
    offset: 0,
}

describe('viewer widget frames', () => {
    it('updates canvas dropdown choices from saved and refreshed SQL results', () => {
        const variables: NotebookVariable[] = [{ name: 'region', type: 'string', value: 'North' }]
        const release: NotebookAppReleaseApi = {
            revision: 1,
            title: 'Regions',
            markdown: '<SQLV2 nodeId="choices" runId="saved" code="SELECT region" />',
            variables,
            published_at: null,
            results_as_of: null,
            has_previous: false,
            layout: {
                tabs: [{ id: 'overview', title: 'Overview' }],
                blocks: [
                    {
                        id: 'region',
                        tab_id: 'overview',
                        kind: 'input',
                        variable: 'region',
                        input_kind: 'query_select',
                        node_id: 'choices',
                        option_column: 'region',
                    },
                ],
            },
        }
        const saved = {
            choices: { result: { columns: ['region'], results: [['North'], ['South']] }, rows: 'complete' as const },
        }
        expect(viewerCanvasInputs(variables, release, {}, saved)[0]).toMatchObject({
            kind: 'query_select',
            options: ['North', 'South'],
        })
        const refreshed = { choices: { ...output, result: { columns: ['region'], results: [['East']] } } }
        expect(viewerCanvasInputs(variables, release, refreshed, saved)[0].options).toEqual(['East'])
        expect(viewerCanvasInputs(variables, release, {}, {})[0].options).toEqual([])
    })

    it('serves canvas rows only for a matching export, placement, version and pinned source run', async () => {
        const load = jest.fn(async () => authorized)
        const exports = [{ slot: 'records', source_node_id: 'weekly' }]
        const session = viewerWidgetSession({ weekly: output }, 'card', 'active', exports)
        expect((await session.read('records', 0, 1, load)).rows).toEqual([['first']])
        expect(load).toHaveBeenCalledWith(0, 0, 'pinned')
        load.mockClear()
        for (const unavailable of [
            viewerWidgetSession({}, 'card', 'active', exports),
            viewerWidgetSession({ weekly: output }, 'card', 'active', []),
            viewerWidgetSession({ weekly: output }, 'card', 'other-version', exports),
            viewerWidgetSession({ other: output }, 'card', 'active', exports),
        ]) {
            await expect(unavailable.read('records', 0, 1, load)).rejects.toThrow('unavailable')
        }
        expect(load).not.toHaveBeenCalled()
    })
    it('routes results to the declared placement, version and logical slot', () => {
        expect(viewerWidgetFrames({ weekly: output }, 'other', 'active').size).toBe(0)
        expect(viewerWidgetFrames({ weekly: output }, 'card', 'older').size).toBe(0)
        expect(viewerWidgetFrames({ weekly: output }, 'card', 'active').get('records')).toEqual({
            sourceNodeId: 'weekly',
            runId: 'pinned',
            output,
        })
    })

    it('reports loading and failure only for the affected canvas source', async () => {
        const controls = {
            inputs: [],
            changeInput: jest.fn(),
            apply: jest.fn(),
            setAuto: jest.fn(),
            setLegacyControls: jest.fn(),
            refreshState: { auto: true, busy: true, dirty: false, failed: false },
        }
        const exports = [
            { slot: 'records', source_node_id: 'weekly' },
            { slot: 'pending', source_node_id: 'slow' },
        ]
        const loading = viewerWidgetSession({ weekly: output }, 'card', 'active', exports, controls, {
            weekly: { loading: false },
            slow: { loading: true },
        })
        expect(loading.canvas?.pendingFrames).toEqual(['pending'])
        expect((await loading.read('records', 0, 1, async () => authorized)).rows).toEqual([['first']])
        const failed = viewerWidgetSession({ weekly: output }, 'card', 'active', exports, controls, {
            weekly: { loading: false },
            slow: { loading: false, error: 'Unknown table private_warehouse_table' },
        })
        expect(failed.canvas?.pendingFrames).toEqual([])
        expect(failed.canvas?.frames.pending).not.toEqual(loading.canvas?.frames.pending)
        await expect(failed.read('pending', 0, 1, async () => authorized)).rejects.toThrow(
            'This dataframe is unavailable for this canvas release.'
        )
        const failedBound = viewerWidgetSession({ weekly: output }, 'card', 'active', exports, controls, {
            weekly: { loading: false, error: 'Unknown table private_warehouse_table' },
        })
        expect((await failedBound.read('records', 0, 1, async () => authorized)).rows).toEqual([['first']])
        expect(failedBound.queryState?.error).toContain('earlier run')
        const refreshing = viewerWidgetSession({ weekly: output }, 'card', 'active', exports, controls, {
            weekly: { loading: true },
        })
        expect(refreshing.canvas?.availableFrames).toEqual(['records'])
        expect(refreshing.canvas?.pendingFrames).toEqual(['records'])
        expect((await refreshing.read('records', 0, 1, async () => authorized)).rows).toEqual([['first']])
        const firstFailure = viewerWidgetSession({}, 'card', 'active', undefined, undefined, {
            weekly: { loading: false, error: 'failed', widgetSlots: output.widgetSlots },
        })
        expect(firstFailure.queryState?.error).toContain('earlier run')
    })

    it('pages viewer rows and refuses a changed source or an unexpected column', () => {
        expect(viewerWidgetPage(authorized, 'weekly', output, 0, 1)).toMatchObject({
            rows: [['first']],
            nextOffset: 1,
            truncated: true,
            runId: 'pinned',
        })
        expect(viewerWidgetPage(authorized, 'weekly', output, 1, 1)).toMatchObject({
            rows: [['second']],
            nextOffset: null,
            truncated: false,
        })
        expect(() => viewerWidgetPage(authorized, 'other', output, 0, 1)).toThrow('input changed')
        expect(() => viewerWidgetPage({ ...authorized, columns: [] }, 'weekly', output, 0, 1)).toThrow(
            'columns changed'
        )
    })
})

it('checks the authorized source run without fetching any saved rows', async () => {
    const session = viewerWidgetSession({ weekly: output }, 'card', 'active')
    const readMetadata = async (offset: number, limit: number, runId?: string): Promise<WidgetFrameApi> => {
        if (offset !== 0 || limit !== 0) {
            throw new Error('Saved rows have expired')
        }
        return { ...authorized, runId: runId ?? 'latest' }
    }
    await expect(session.read('records', 1, 1, readMetadata)).resolves.toMatchObject({ rows: [['second']] })
    await expect(session.read('records', 0, 1, async () => ({ ...authorized, runId: 'changed' }))).rejects.toThrow(
        'source run changed'
    )
})

it('preserves integer identifiers before browser JSON decoding', () => {
    const result = parseWidgetQueryResponse(
        '{"results":[[9007199254740991,9007199254740993,-9007199254740993,1.5e17,"id \\"9007199254740993\\""]]}'
    )
    expect(result).toEqual({
        results: [[9007199254740991, '9007199254740993', '-9007199254740993', 1.5e17, 'id "9007199254740993"']],
    })
})
