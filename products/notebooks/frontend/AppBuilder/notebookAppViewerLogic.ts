import { MakeLogicType, actions, afterMount, kea, key, listeners, path, props, reducers, selectors } from 'kea'
import { loaders } from 'kea-loaders'
import posthog from 'posthog-js'

import api from 'lib/api'
import { readableErrorMessage } from 'lib/api-error'
import { ConcurrencyController } from 'lib/utils/concurrencyController'
import { uuid } from 'lib/utils/dom'
import { objectsEqual } from 'lib/utils/objects'
import {
    coerceNotebookVariableValue,
    parseNotebookVariables,
    type NotebookVariable,
    type NotebookVariableValue,
} from 'scenes/notebooks/Notebook/notebookVariables'

import { performQuery } from '~/queries/query'
import { HogQLQuery, HogQLQueryResponse, NodeKind, ProductKey } from '~/queries/schema/schema-general'

import {
    notebooksAppComputeCreate,
    notebooksAppDraftComputeCreate,
    notebooksAppDraftQueriesCreate,
    notebooksAppQueriesCreate,
    notebooksAppReleaseRetrieve,
} from '../generated/api'
import type {
    NotebookAppComputeResultApi,
    NotebookAppReleaseApi,
    NotebookAppViewerQueryApi,
} from '../generated/api.schemas'
import { type PublishedRunResult, restorePublishedResults } from './notebookAppPublishedResults'
import { restoreAppInputs } from './notebookAppViewLink'
import { parseWidgetQueryResponse } from './viewerWidgetFrames'

export interface ViewerProps {
    shortId: string
    project: string
    sessionId: string
    initialInputs?: unknown
    draft?: NotebookAppReleaseApi
}
export interface ViewerOutput {
    query: string
    result: HogQLQueryResponse
    generation: number
    widgetSlots: NonNullable<NotebookAppViewerQueryApi['widget_slots']>
}
export interface PrivateCellState {
    result?: { data: NotebookAppComputeResultApi; inputs: NotebookVariable[] }
    loading: boolean
    error?: string
}
export interface ViewerResults {
    outputs: Record<string, ViewerOutput>
    variables: NotebookVariable[]
    updatedAt: string
}

export interface ViewerQueryState {
    loading: boolean
    error?: string
    widgetSlots?: ViewerOutput['widgetSlots']
}

function exposedVariables(release: NotebookAppReleaseApi): NotebookVariable[] {
    return parseNotebookVariables(release.variables).filter((variable) =>
        release.layout.blocks.some(
            (block) =>
                block.kind === 'input' &&
                (block.variable === variable.name ||
                    (block.input_kind === 'table' && block.table_columns?.includes(variable.name)) ||
                    (block.input_kind === 'date_range' && block.end_variable === variable.name))
        )
    )
}

async function executeViewerQuery(
    plan: NotebookAppViewerQueryApi,
    project: string,
    controller: AbortController,
    force: boolean
): Promise<HogQLQueryResponse> {
    const queryId = uuid()
    const cancel = (): void => {
        void api
            .cancelQuery(queryId, Number(project))
            .catch((error) => console.warn('Failed cancelling viewer query', error))
    }
    controller.signal.addEventListener('abort', cancel, { once: true })
    try {
        return await performQuery<HogQLQuery>(
            {
                kind: NodeKind.HogQLQuery,
                query: plan.query,
                ...(plan.widget_slots?.length ? { limit: 5000 } : {}),
                tags: { productKey: ProductKey.NOTEBOOKS },
            },
            {
                signal: controller.signal,
                queryTelemetry: 'metadata',
                parseJSON: plan.widget_slots?.length ? parseWidgetQueryResponse : undefined,
            },
            force ? 'force_blocking' : 'blocking',
            queryId
        )
    } finally {
        controller.signal.removeEventListener('abort', cancel)
    }
}

function frameGeneration(previous: ViewerOutput | undefined, result: HogQLQueryResponse): number {
    if (!previous) {
        return 1
    }
    const before = previous.result
    const fields = ['columns', 'types', 'results', 'hasMore'] as const
    return fields.every((key) => objectsEqual(before[key], result[key])) ? previous.generation : previous.generation + 1
}

async function resolveViewerOutputs(
    plans: NotebookAppViewerQueryApi[],
    previousOutputs: Record<string, ViewerOutput> | undefined,
    project: string,
    force: boolean,
    controller: AbortController,
    canvas: boolean,
    retryIds: Set<string>,
    onProgress: (outputs: Record<string, ViewerOutput>, states: Record<string, ViewerQueryState>) => void
): Promise<{ outputs: Record<string, ViewerOutput>; queried: boolean }> {
    const outputs: Record<string, ViewerOutput> = Object.create(null)
    const states: Record<string, ViewerQueryState> = Object.create(null)
    const queries = new ConcurrencyController(4)
    const pending: Promise<void>[] = []
    let completed = 0
    for (const plan of plans) {
        const previous =
            previousOutputs && Object.hasOwn(previousOutputs, plan.node_id) ? previousOutputs[plan.node_id] : undefined
        states[plan.node_id] = { loading: false, widgetSlots: plan.widget_slots ?? [] }
        if (!canvas && !force && !previous && plan.matches_defaults) {
            continue
        }
        const needsWidgetRows = !!plan.widget_slots?.length && !previous?.widgetSlots.length
        if (!force && !retryIds.has(plan.node_id) && !needsWidgetRows && previous?.query === plan.query) {
            outputs[plan.node_id] = { ...previous, widgetSlots: plan.widget_slots ?? [] }
            continue
        }
        states[plan.node_id] = { ...states[plan.node_id], loading: true }
        if (previous) {
            outputs[plan.node_id] = previous
        }
        pending.push(
            queries.run({
                abortController: controller,
                fn: async () => {
                    try {
                        const result = await executeViewerQuery(
                            plan,
                            project,
                            controller,
                            force || retryIds.has(plan.node_id)
                        )
                        if (controller.signal.aborted) {
                            throw new DOMException('Aborted', 'AbortError')
                        }
                        outputs[plan.node_id] = {
                            query: plan.query,
                            result,
                            generation:
                                canvas && !force ? frameGeneration(previous, result) : (previous?.generation ?? 0) + 1,
                            widgetSlots: plan.widget_slots ?? [],
                        }
                        states[plan.node_id] = { ...states[plan.node_id], loading: false }
                        completed++
                    } catch (error) {
                        if (controller.signal.aborted) {
                            throw new DOMException('Aborted', 'AbortError')
                        }
                        states[plan.node_id] = {
                            ...states[plan.node_id],
                            loading: false,
                            error: readableErrorMessage(error) || 'Could not load this source. Refresh to try again.',
                        }
                    }
                    onProgress({ ...outputs }, { ...states })
                },
            })
        )
    }
    onProgress({ ...outputs }, { ...states })
    await Promise.all(pending)
    return { outputs, queried: completed > 0 }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface notebookAppViewerLogicValues {
    auto: boolean
    chartFilterVariables: NotebookVariable[]
    dirty: boolean
    nativeOutputIds: string[] | null
    privateCells: Record<string, PrivateCellState>
    publishedResults: Record<string, PublishedRunResult>
    publishedResultsLoading: boolean
    queryStates: Record<string, ViewerQueryState>
    refreshFailed: boolean
    release: NotebookAppReleaseApi | null
    releaseFailed: boolean
    releaseLoading: boolean
    results: ViewerResults | null
    resultsLoading: boolean
    variables: NotebookVariable[]
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface notebookAppViewerLogicActions {
    changeInput: (
        name: string,
        value: NotebookVariableValue
    ) => {
        name: string
        value: NotebookVariableValue
    }
    changeInputs: (changes: Record<string, NotebookVariableValue>) => {
        changes: Record<string, NotebookVariableValue>
    }
    loadRelease: () => any
    loadReleaseFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadReleaseSuccess: (
        release: NotebookAppReleaseApi,
        payload?: any
    ) => {
        release: NotebookAppReleaseApi
        payload?: any
    }
    receiveQueryProgress: (
        outputs: Record<string, ViewerOutput>,
        states: Record<string, ViewerQueryState>,
        variables: NotebookVariable[]
    ) => {
        outputs: Record<string, ViewerOutput>
        states: Record<string, ViewerQueryState>
        variables: NotebookVariable[]
    }
    refresh: (force?: boolean) => boolean
    refreshFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    refreshSuccess: (
        results: ViewerResults,
        payload?: boolean
    ) => {
        results: ViewerResults
        payload?: boolean
    }
    restore: (release: NotebookAppReleaseApi) => NotebookAppReleaseApi
    restoreFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    restoreSuccess: (
        publishedResults: Record<string, PublishedRunResult>,
        payload?: NotebookAppReleaseApi
    ) => {
        publishedResults: Record<string, PublishedRunResult>
        payload?: NotebookAppReleaseApi
    }
    runPrivateCell: (
        nodeId: string,
        cellType: string
    ) => {
        cellType: string
        nodeId: string
    }
    setAuto: (auto: boolean) => {
        auto: boolean
    }
    setNativeOutputIds: (ids: string[]) => {
        ids: string[]
    }
    setPrivateCell: (
        nodeId: string,
        state: PrivateCellState
    ) => {
        nodeId: string
        state: PrivateCellState
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface notebookAppViewerLogicMeta {
    key: string
    __keaTypeGenInternalSelectorTypes: {
        chartFilterVariables: (
            variables: NotebookVariable[],
            release: NotebookAppReleaseApi | null
        ) => NotebookVariable[]
        dirty: (
            variables: NotebookVariable[],
            results: ViewerResults | null,
            release: NotebookAppReleaseApi | null
        ) => boolean
    }
}

export type notebookAppViewerLogicType = MakeLogicType<
    notebookAppViewerLogicValues,
    notebookAppViewerLogicActions,
    ViewerProps,
    notebookAppViewerLogicMeta
>

export const notebookAppViewerLogic = kea<notebookAppViewerLogicType>([
    props({} as ViewerProps),
    key((props) => props.sessionId),
    path((key) => ['products', 'notebooks', 'appBuilder', 'notebookAppViewerLogic', key]),
    actions({
        receiveQueryProgress: (
            outputs: Record<string, ViewerOutput>,
            states: Record<string, ViewerQueryState>,
            variables: NotebookVariable[]
        ) => ({
            outputs,
            states,
            variables,
        }),
        setNativeOutputIds: (ids: string[]) => ({ ids }),
        runPrivateCell: (nodeId: string, cellType: string) => ({ nodeId, cellType }),
        setPrivateCell: (nodeId: string, state: PrivateCellState) => ({ nodeId, state }),
        changeInput: (name: string, value: NotebookVariableValue) => ({ name, value }),
        changeInputs: (changes: Record<string, NotebookVariableValue>) => ({ changes }),
        setAuto: (auto: boolean) => ({ auto }),
    }),
    loaders(({ props, values, cache, actions }) => ({
        release: [
            null as NotebookAppReleaseApi | null,
            {
                loadRelease: async () => {
                    if (props.draft) {
                        return props.draft
                    }
                    const controller = new AbortController()
                    cache.disposables.add(() => () => controller.abort(), 'release', { pauseOnPageHidden: false })
                    return await notebooksAppReleaseRetrieve(props.project, props.shortId, {
                        signal: controller.signal,
                    })
                },
            },
        ],
        publishedResults: [
            {} as Record<string, PublishedRunResult>,
            {
                restore: async (
                    release: NotebookAppReleaseApi,
                    breakpoint
                ): Promise<Record<string, PublishedRunResult>> => {
                    const controller = new AbortController()
                    cache.disposables.add(() => () => controller.abort(), 'publishedResults', {
                        pauseOnPageHidden: false,
                    })
                    const results = await restorePublishedResults(props, release, controller)
                    breakpoint()
                    return results
                },
            },
        ],
        results: [
            null as ViewerResults | null,
            {
                refresh: async (force: boolean = false, breakpoint): Promise<ViewerResults> => {
                    const controller = new AbortController()
                    cache.disposables.add(() => () => controller.abort(), 'viewerQueries', { pauseOnPageHidden: false })
                    const { release, variables, results } = values
                    await breakpoint(250)
                    if (!release) {
                        throw new Error('Open a published app before refreshing results.')
                    }
                    const options = { signal: controller.signal }
                    try {
                        const request = { revision: release.revision, variables }
                        const plans = props.draft
                            ? await notebooksAppDraftQueriesCreate(
                                  props.project,
                                  props.shortId,
                                  { ...request, layout: release.layout },
                                  options
                              )
                            : await notebooksAppQueriesCreate(props.project, props.shortId, request, options)
                        breakpoint()
                        actions.setNativeOutputIds(plans.map((plan) => plan.node_id))
                        const { outputs, queried } = await resolveViewerOutputs(
                            plans,
                            results?.outputs,
                            props.project,
                            force,
                            controller,
                            release.layout.blocks.some((block) => block.canvas_exports !== undefined),
                            new Set(
                                Object.keys(values.queryStates).filter(
                                    (id) => values.queryStates[id].error || values.queryStates[id].loading
                                )
                            ),
                            (outputs, states) => {
                                if (controller.signal.aborted) {
                                    throw new DOMException('Aborted', 'AbortError')
                                }
                                breakpoint()
                                actions.receiveQueryProgress(
                                    outputs,
                                    states,
                                    results?.variables ?? exposedVariables(release)
                                )
                            }
                        )
                        breakpoint()
                        if (queried) {
                            const defaults = exposedVariables(release)
                            posthog.capture('notebook app viewer results updated', {
                                short_id: props.shortId,
                                revision: release.revision,
                                failed_sources: Object.values(values.queryStates).filter((state) => state.error).length,
                                filtered: !objectsEqual(variables, defaults),
                                filtered_by_list: variables.some(
                                    (variable, index) =>
                                        variable.type === 'list' &&
                                        !objectsEqual(variable.value, defaults[index]?.value)
                                ),
                            })
                        }
                        return {
                            outputs,
                            variables,
                            updatedAt: queried ? new Date().toISOString() : results?.updatedAt || '',
                        }
                    } catch (error) {
                        controller.abort()
                        breakpoint()
                        throw error
                    }
                },
            },
        ],
    })),
    reducers(({ props }) => ({
        queryStates: [
            {} as Record<string, ViewerQueryState>,
            {
                loadReleaseSuccess: () => ({}),
                receiveQueryProgress: (_, { states }) => states,
                refreshFailure: (states, { error }) =>
                    Object.fromEntries(
                        Object.entries(states).map(([id, state]) => [
                            id,
                            state.loading ? { loading: false, error } : state,
                        ])
                    ),
            },
        ],
        results: [
            null as ViewerResults | null,
            {
                loadReleaseSuccess: () => null,
                receiveQueryProgress: (previous, { outputs, variables }) => ({
                    outputs,
                    variables,
                    updatedAt: previous?.updatedAt ?? '',
                }),
            },
        ],
        nativeOutputIds: [
            null as string[] | null,
            { loadReleaseSuccess: () => null, setNativeOutputIds: (_, { ids }) => ids },
        ],
        privateCells: [
            {} as Record<string, PrivateCellState>,
            {
                loadReleaseSuccess: () => ({}),
                setPrivateCell: (cells, { nodeId, state }) => ({ ...cells, [nodeId]: state }),
            },
        ],
        variables: [
            [] as NotebookVariable[],
            {
                loadReleaseSuccess: (_, { release }) =>
                    restoreAppInputs(exposedVariables(release), props.initialInputs, release.layout.blocks),
                changeInputs: (variables, { changes }) =>
                    variables.map((v) =>
                        Object.hasOwn(changes, v.name)
                            ? { ...v, value: coerceNotebookVariableValue(v.type, changes[v.name]) }
                            : v
                    ),
            },
        ],
        auto: [true, { setAuto: (_, { auto }) => auto }],
        releaseFailed: [false, { loadRelease: () => false, loadReleaseFailure: () => true }],
        refreshFailed: [
            false,
            {
                refresh: () => false,
                refreshFailure: () => true,
                receiveQueryProgress: (_, { states }) => Object.values(states).some((state) => !!state.error),
            },
        ],
    })),
    selectors({
        chartFilterVariables: [
            (s) => [s.variables, s.release],
            (variables: NotebookVariable[], release: NotebookAppReleaseApi | null): NotebookVariable[] => {
                const tableColumns = new Set(
                    release?.layout.blocks.flatMap((block) =>
                        block.kind === 'input' && block.input_kind === 'table'
                            ? [block.variable, ...(block.table_columns ?? [])]
                            : []
                    )
                )
                return variables.filter((variable) => !tableColumns.has(variable.name))
            },
        ],
        dirty: [
            (s) => [s.variables, s.results, s.release],
            (
                variables: NotebookVariable[],
                results: ViewerResults | null,
                release: NotebookAppReleaseApi | null
            ): boolean => {
                const applied = results?.variables ?? (release ? exposedVariables(release) : [])
                return !objectsEqual(variables, applied)
            },
        ],
    }),
    listeners(({ actions, props, values, cache }) => ({
        loadRelease: () => cache.disposables.dispose('viewerQueries'),
        runPrivateCell: async ({ nodeId, cellType }) => {
            const { release, variables, privateCells } = values
            if (!release) {
                return
            }
            const controller = new AbortController()
            cache.disposables.add(() => () => controller.abort(), 'privateCell-' + nodeId, { pauseOnPageHidden: false })
            const result = privateCells[nodeId]?.result
            actions.setPrivateCell(nodeId, { result, loading: true })
            try {
                const body = { node_id: nodeId, revision: release.revision, variables }
                const options = { signal: controller.signal }
                const data = props.draft
                    ? await notebooksAppDraftComputeCreate(
                          props.project,
                          props.shortId,
                          { ...body, layout: release.layout },
                          options
                      )
                    : await notebooksAppComputeCreate(props.project, props.shortId, body, options)
                if (!controller.signal.aborted && values.release === release) {
                    actions.setPrivateCell(nodeId, { result: { data, inputs: variables }, loading: false })
                    posthog.capture('notebook app viewer calculation ran', {
                        short_id: props.shortId,
                        cell_type: cellType,
                    })
                }
            } catch (error) {
                if (!controller.signal.aborted && values.release === release) {
                    actions.setPrivateCell(nodeId, {
                        result,
                        loading: false,
                        error:
                            readableErrorMessage(error) ||
                            'Could not run this calculation. Check your data access and try again.',
                    })
                }
            }
        },
        loadReleaseSuccess: ({ release }) => {
            actions.restore(release)
            if (values.dirty || release.layout.blocks.some((block) => block.canvas_exports?.length)) {
                actions.refresh()
            }
            posthog.capture(props.draft ? 'notebook app draft previewed' : 'notebook app viewed', {
                short_id: props.shortId,
                revision: release.revision,
            })
        },
        changeInput: ({ name, value }) => {
            const current = values.variables.find((variable) => variable.name === name)
            if (current && !objectsEqual(current.value, coerceNotebookVariableValue(current.type, value))) {
                actions.changeInputs({ [name]: value })
            }
        },
        changeInputs: () => {
            if (values.auto) {
                actions.refresh()
            }
        },
        setAuto: ({ auto }) => {
            if (auto && values.dirty) {
                actions.refresh()
            }
        },
    })),
    afterMount(({ actions }) => {
        actions.loadRelease()
    }),
])
