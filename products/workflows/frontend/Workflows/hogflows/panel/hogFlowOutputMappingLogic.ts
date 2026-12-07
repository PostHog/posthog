import { MakeLogicType, actions, connect, kea, key, listeners, path, props, reducers, selectors } from 'kea'
import { loaders } from 'kea-loaders'

import api from 'lib/api'
import { escapeRegex } from 'lib/utils/actions'
import { objectsEqual } from 'lib/utils/objects'

import type { CyclotronJobInvocationGlobals, HogFunctionTemplateType } from '../../../../../../frontend/src/types'
import { WorkflowLogicProps, sanitizeWorkflow, workflowLogic } from '../../workflowLogic'
import { OutputMappingSuggestion } from '../hogFlowEditorLogic'
import { hogFlowEditorLogic } from '../hogFlowEditorLogic'
import { getRegisteredActionNodeCategories } from '../registry/actions/actionNodeRegistry'
import { reportEmailTest } from '../steps/email/emailTestReport'
import type { HogflowTestResult } from '../steps/types'
import { createExampleEvent } from '../testEventFactory'
import type { HogFlowAction } from '../types'
import type { HogFlow, HogFlowActionNode } from '../types'
import { hogFlowEditorTestLogic } from './testing/hogFlowEditorTestLogic'

export type OutputMapping = { key: string; result_path: string; spread?: boolean | null }
// The variable types the output schema of an AI task step can express. Other input types stay
// selectable only from the variables tab.
export type WorkflowVariableType = 'string' | 'number' | 'boolean' | 'json'
export const WORKFLOW_VARIABLE_TYPE_OPTIONS: { value: WorkflowVariableType; label: string }[] = [
    { value: 'string', label: 'Text' },
    { value: 'number', label: 'Number' },
    { value: 'boolean', label: 'True or false' },
    { value: 'json', label: 'JSON' },
]

// A key must be addressable as `variables.<key>` in a template, so only identifier characters survive.
export function sanitizeVariableKey(key: string): string {
    return key.replace(/[^A-Za-z0-9_]+/g, '_')
}

// Names the task result uses for itself (RUN_OUTPUT_RESERVED_KEYS in the tasks API), which it refuses as fields.
const RESERVED_AGENT_FIELD_NAMES = new Set([
    'final_message',
    'pr_url',
    'pr_urls',
    'head_branches',
    'pr_state',
    'pr_merged',
    'ci_status',
    'commit_push',
])

// Results the task returns on its own. Every AI task step keeps one row for each, under a key the author can rename.
export const AI_TASK_BUILT_IN_RESULTS = [
    { key: 'final_message', result_path: 'final_message', label: 'Final message' },
    { key: 'pr_urls', result_path: 'pr_urls', label: 'PR links' },
]
const BUILT_IN_RESULT_PATHS = new Set(AI_TASK_BUILT_IN_RESULTS.map((result) => result.result_path))
// The final message is text, so a saved path into it, such as `final_message.dates`, never reads a value.
const READS_INTO_FINAL_MESSAGE = /^(final_message|\[["']final_message["']\])(\.|\[["'])/
const CANONICAL_FIELD = /^output\.([A-Za-z_][A-Za-z0-9_]*)$/
const NESTED_FIELD = /^output\.([A-Za-z_][A-Za-z0-9_]*)[.[]/
// The tasks API refuses any other agent field name, and more than MAX_AGENT_FIELDS fields.
const AGENT_FIELD_NAME = /^[A-Za-z_][A-Za-z0-9_]{0,63}$/
const MAX_AGENT_FIELDS = 20

function isAiTaskAction(action: HogFlowAction): boolean {
    return action.type === 'function' && action.config.template_id === 'template-posthog-create-task'
}

// Whether another row's path reads the agent field `field`, whole or a part of it.
function isFieldInUse(field: string, rows: OutputMapping[], exceptIndex: number): boolean {
    return rows.some(
        (row, i) =>
            i !== exceptIndex &&
            [`output.${field}`, `output["${field}"]`, `output['${field}']`].some(
                (prefix) =>
                    row.result_path === prefix ||
                    row.result_path.startsWith(`${prefix}.`) ||
                    row.result_path.startsWith(`${prefix}[`)
            )
    )
}

// One key per row: the agent returns a field named after the variable it fills. A saved `final_message.<x>`
// row asks the agent for its key instead; every other saved row stays as it is.
function toKeyRows(mappings: OutputMapping[], takenKeys: Set<string>): OutputMapping[] {
    const fields = new Set(mappings.flatMap((m) => CANONICAL_FIELD.exec(m.result_path)?.slice(1, 2) ?? []))
    const requested = new Set(fields)
    // A row reading into a field no row asks for supplies nothing, so it does not take the key from a legacy row.
    const suppliesNothing = (m: OutputMapping): boolean => {
        const nested = NESTED_FIELD.exec(m.result_path)?.[1]
        return READS_INTO_FINAL_MESSAGE.test(m.result_path) || (!!nested && !requested.has(nested))
    }
    const keys = new Set(mappings.filter((m) => !suppliesNothing(m)).map((m) => m.key))
    const converted = new Set<string>()
    const rows = mappings
        .flatMap((mapping) => {
            if (!READS_INTO_FINAL_MESSAGE.test(mapping.result_path)) {
                return [mapping]
            }
            // The row never stored a value, so another row that writes its variable keeps it.
            if (keys.has(mapping.key)) {
                return []
            }
            if (
                !AGENT_FIELD_NAME.test(mapping.key) ||
                RESERVED_AGENT_FIELD_NAMES.has(mapping.key) ||
                fields.has(mapping.key) ||
                fields.size >= MAX_AGENT_FIELDS
            ) {
                return [mapping]
            }
            keys.add(mapping.key)
            fields.add(mapping.key)
            converted.add(mapping.key)
            return [{ key: mapping.key, result_path: `output.${mapping.key}` }]
        })
        // The engine stores rows in order, so a row that supplies nothing would overwrite the converted value.
        .filter((row) => !(converted.has(row.key) && suppliesNothing(row)))
    const taken = new Set([...takenKeys, ...rows.map((row) => row.key)])
    for (const builtIn of AI_TASK_BUILT_IN_RESULTS) {
        if (!rows.some((row) => row.result_path === builtIn.result_path)) {
            let key = builtIn.key
            for (let n = 2; taken.has(key); n++) {
                key = `${builtIn.key}_${n}`
            }
            rows.push({ key, result_path: builtIn.result_path })
        }
    }
    return rows
}

function keysOtherStepsWrite(workflow: HogFlow, actionId: string | undefined): Set<string> {
    return new Set(
        workflow.actions
            .filter((action) => action.id !== actionId)
            .flatMap((action) => normalizeOutputVariable(action.output_variable))
            .map((mapping) => mapping.key)
    )
}

// The step's own key when another step's config reads `{variables.<key>}`.
function keysOtherStepsRead(workflow: HogFlow, actionId: string | undefined, key: string | undefined): Set<string> {
    if (!key) {
        return new Set()
    }
    const others = JSON.stringify(workflow.actions.filter((action) => action.id !== actionId))
    return new RegExp(`variables\\.${escapeRegex(key)}(?![A-Za-z0-9_])`).test(others) ? new Set([key]) : new Set()
}

function renameVariable(variables: NonNullable<HogFlow['variables']>, from: string, to: string): HogFlow['variables'] {
    return variables.map((variable) =>
        variable.key === from
            ? { ...variable, key: to, label: variable.label === from ? to : variable.label }
            : variable
    )
}

// Renaming a key another step writes, or an agent field another row reads into, would leave that writer or reader behind.
// Renaming a key that later steps read, or that another row of this step also writes, would leave them behind.
function isSharedKey(
    row: OutputMapping,
    index: number,
    rows: OutputMapping[],
    otherStepsKeys: Set<string>,
    referencedKeys: Set<string>
): boolean {
    return (
        !!row.key &&
        (otherStepsKeys.has(row.key) ||
            referencedKeys.has(row.key) ||
            rows.some((mapping, i) => i !== index && mapping.key === row.key) ||
            (row.result_path === `output.${row.key}` && isFieldInUse(row.key, rows, index)))
    )
}

function isRefusedKey(
    name: string,
    index: number,
    rows: OutputMapping[],
    variables: HogFlow['variables'],
    otherStepsKeys: Set<string>,
    referencedKeys: Set<string>
): boolean {
    const row = rows[index]
    return (
        rows.some((mapping, i) => i !== index && mapping.key === name) ||
        (!!row.key && !!variables?.some((variable) => variable.key === name)) ||
        otherStepsKeys.has(name) ||
        isSharedKey(row, index, rows, otherStepsKeys, referencedKeys) ||
        (!BUILT_IN_RESULT_PATHS.has(row.result_path) && isFieldInUse(name, rows, index)) ||
        (!BUILT_IN_RESULT_PATHS.has(row.result_path) && RESERVED_AGENT_FIELD_NAMES.has(name))
    )
}

// The tasks API also rejects a leading digit, so an agent field name gets an underscore in front.
export function sanitizeAgentFieldName(name: string): string {
    return sanitizeVariableKey(name).replace(/^(\d)/, '_$1').slice(0, 64)
}

export function normalizeOutputVariable(raw: HogFlowAction['output_variable']): OutputMapping[] {
    if (!raw) {
        return []
    }
    if (Array.isArray(raw)) {
        return raw.map((v) => ({ key: v.key, result_path: v.result_path || '', spread: v.spread }))
    }
    if (raw.key) {
        return [{ key: raw.key, result_path: raw.result_path || '', spread: raw.spread }]
    }
    return []
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface hogFlowOutputMappingLogicValues {
    selectedNode: HogFlowActionNode | null // hogFlowEditorLogic
    accumulatedVariables: Record<string, any> // hogFlowEditorTestLogic
    sampleGlobals: CyclotronJobInvocationGlobals | null // hogFlowEditorTestLogic
    hogFunctionTemplatesById: Record<string, HogFunctionTemplateType> // workflowLogic
    isViewOnly: boolean // workflowLogic
    workflow: HogFlow // workflowLogic
    mappings: OutputMapping[]
    pendingPath: string | null
    pendingSuggestions: OutputMappingSuggestion[]
    selectedAction: HogFlowAction | null
    selectedActionId: string | null
    shakePickButton: boolean
    suggestions: OutputMappingSuggestion[]
    suggestionsLoading: boolean
    testError: string | null
    testLoading: boolean
    testResultData: unknown | null
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface hogFlowOutputMappingLogicActions {
    addMapping: () => {
        value: true
    }
    applySuggestion: (suggestion: OutputMappingSuggestion) => {
        suggestion: OutputMappingSuggestion
    }
    assignPendingPathToMapping: (
        index: number,
        path: string
    ) => {
        index: number
        path: string
    }
    cancelPendingPath: () => {
        value: true
    }
    initMappings: (mappings: OutputMapping[]) => {
        mappings: OutputMapping[]
    }
    loadSuggestions: (_: any) => any
    loadSuggestionsFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadSuggestionsSuccess: (
        suggestions: OutputMappingSuggestion[],
        payload?: any
    ) => {
        suggestions: OutputMappingSuggestion[]
        payload?: any
    }
    removeMapping: (index: number) => {
        index: number
    }
    runOutputTest: () => {
        value: true
    }
    selectPath: (path: string) => {
        path: string
    }
    setAgentField: (
        index: number,
        name: string
    ) => {
        index: number
        name: string
    }
    setMappingVariable: (
        index: number,
        key: string
    ) => {
        index: number
        key: string
    }
    setMappings: (mappings: OutputMapping[]) => {
        mappings: OutputMapping[]
    }
    setSelectedActionId: (actionId: string | null) => {
        actionId: string | null
    }
    setShakePickButton: (shake: boolean) => {
        shake: boolean
    }
    setTestError: (error: string | null) => {
        error: string | null
    }
    setTestLoading: (loading: boolean) => {
        loading: boolean
    }
    setTestResultData: (data: unknown | null) => {
        data: unknown
    }
    setVariableDescription: (
        key: string,
        description: string
    ) => {
        description: string
        key: string
    }
    setVariableType: (
        key: string,
        type: WorkflowVariableType
    ) => {
        key: string
        type: WorkflowVariableType
    }
    triggerShake: () => {
        value: true
    }
    updateMappingResultPath: (
        index: number,
        path: string
    ) => {
        index: number
        path: string
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface hogFlowOutputMappingLogicMeta {
    key: string
    __keaTypeGenInternalSelectorTypes: {
        selectedAction: (selectedNode: HogFlowActionNode | null) => HogFlowAction | null
        pendingSuggestions: (
            suggestions: OutputMappingSuggestion[],
            mappings: OutputMapping[]
        ) => OutputMappingSuggestion[]
    }
}

export type hogFlowOutputMappingLogicType = MakeLogicType<
    hogFlowOutputMappingLogicValues,
    hogFlowOutputMappingLogicActions,
    WorkflowLogicProps,
    hogFlowOutputMappingLogicMeta
>

export const hogFlowOutputMappingLogic = kea<hogFlowOutputMappingLogicType>([
    path((key) => [
        'products',
        'workflows',
        'frontend',
        'Workflows',
        'hogflows',
        'panel',
        'hogFlowOutputMappingLogic',
        key,
    ]),
    props({} as WorkflowLogicProps),
    key((props) => props.id ?? 'new'),
    connect((props: WorkflowLogicProps) => ({
        values: [
            workflowLogic(props),
            ['workflow', 'hogFunctionTemplatesById', 'isViewOnly'],
            hogFlowEditorLogic,
            ['selectedNode'],
            hogFlowEditorTestLogic(props),
            ['sampleGlobals', 'accumulatedVariables'],
        ],
    })),
    actions({
        setSelectedActionId: (actionId: string | null) => ({ actionId }),
        initMappings: (mappings: OutputMapping[]) => ({ mappings }),
        setMappings: (mappings: OutputMapping[]) => ({ mappings }),
        updateMappingResultPath: (index: number, path: string) => ({ index, path }),
        setMappingVariable: (index: number, key: string) => ({ index, key }),
        setVariableType: (key: string, type: WorkflowVariableType) => ({ key, type }),
        setVariableDescription: (key: string, description: string) => ({ key, description }),
        setAgentField: (index: number, name: string) => ({ index, name }),
        addMapping: true,
        removeMapping: (index: number) => ({ index }),
        selectPath: (path: string) => ({ path }),
        assignPendingPathToMapping: (index: number, path: string) => ({ index, path }),
        cancelPendingPath: true,
        runOutputTest: true,
        triggerShake: true,
        setTestLoading: (loading: boolean) => ({ loading }),
        setTestError: (error: string | null) => ({ error }),
        setTestResultData: (data: unknown | null) => ({ data }),
        setShakePickButton: (shake: boolean) => ({ shake }),
        applySuggestion: (suggestion: OutputMappingSuggestion) => ({ suggestion }),
    }),
    loaders(({ values }) => ({
        suggestions: {
            __default: [] as OutputMappingSuggestion[],
            loadSuggestions: async (_, breakpoint): Promise<OutputMappingSuggestion[]> => {
                const { selectedNode } = values
                if (!selectedNode) {
                    return []
                }
                const config = selectedNode.data?.config
                const templateId = config && 'template_id' in config ? config.template_id : undefined
                if (!templateId) {
                    return []
                }
                const nodeDef = getRegisteredActionNodeCategories()
                    .flatMap((c) => c.nodes)
                    .find((n) => 'template_id' in n.config && n.config.template_id === templateId)
                if (!nodeDef?.getOutputMappingSuggestions) {
                    return []
                }
                let suggestions: OutputMappingSuggestion[]
                try {
                    suggestions = await nodeDef.getOutputMappingSuggestions()
                } catch {
                    suggestions = []
                }
                breakpoint()
                return suggestions
            },
        },
    })),
    reducers({
        suggestions: {
            setSelectedActionId: () => [],
        },
        selectedActionId: [
            null as string | null,
            {
                setSelectedActionId: (_, { actionId }) => actionId,
            },
        ],
        mappings: [
            [] as OutputMapping[],
            {
                setSelectedActionId: () => [],
                initMappings: (_, { mappings }) => mappings,
                setMappings: (_, { mappings }) => mappings,
                updateMappingResultPath: (state, { index, path }) => {
                    const updated = [...state]
                    updated[index] = { ...updated[index], result_path: path }
                    return updated
                },
                setMappingVariable: (state, { index, key }) => {
                    // Two rows storing into one variable would race; the second pick is dropped.
                    if (key && state.some((mapping, i) => i !== index && mapping.key === key)) {
                        return state
                    }
                    const updated = [...state]
                    updated[index] = { ...updated[index], key }
                    return updated
                },
                addMapping: (state) => [...state, { key: '', result_path: '' }],
                removeMapping: (state, { index }) => state.filter((_, i) => i !== index),
                assignPendingPathToMapping: (state) => state,
            },
        ],
        pendingPath: [
            null as string | null,
            {
                setSelectedActionId: () => null,
                selectPath: (_, { path }) => path,
                assignPendingPathToMapping: () => null,
                cancelPendingPath: () => null,
            },
        ],
        testLoading: [
            false,
            {
                setTestLoading: (_, { loading }) => loading,
            },
        ],
        testError: [
            null as string | null,
            {
                setSelectedActionId: () => null,
                setTestError: (_, { error }) => error,
            },
        ],
        testResultData: [
            null as unknown | null,
            {
                setSelectedActionId: () => null,
                setTestResultData: (_, { data }) => data,
            },
        ],
        shakePickButton: [
            false,
            {
                setShakePickButton: (_, { shake }) => shake,
            },
        ],
    }),
    selectors({
        selectedAction: [
            (s) => [s.selectedNode],
            (selectedNode: null | import('../types').HogFlowActionNode) => selectedNode?.data ?? null,
        ],
        pendingSuggestions: [
            (s) => [s.suggestions, s.mappings],
            (suggestions: OutputMappingSuggestion[], mappings: OutputMapping[]): OutputMappingSuggestion[] => {
                const usedResultPaths = new Set(mappings.map((m) => m.result_path).filter(Boolean))
                const usedKeys = new Set(mappings.map((m) => m.key).filter(Boolean))
                return suggestions.filter((s) => !usedResultPaths.has(s.result_path) && !usedKeys.has(s.key))
            },
        ],
    }),
    listeners(({ actions, values, props }) => {
        const persistMappings = (newMappings: OutputMapping[]): void => {
            const selectedNode = values.selectedNode
            if (!selectedNode) {
                return
            }
            const filtered = newMappings.filter((m) => m.key)
            const toOutput = (m: OutputMapping): Record<string, unknown> => ({
                key: m.key,
                result_path: m.result_path || null,
                ...(m.spread ? { spread: true } : {}),
            })
            const outputVariable =
                filtered.length === 0 ? null : filtered.length === 1 ? toOutput(filtered[0]) : filtered.map(toOutput)
            workflowLogic(props).actions.setWorkflowAction(selectedNode.data.id, {
                ...selectedNode.data,
                output_variable: outputVariable,
            } as HogFlowAction)
        }

        // A mapping can name a variable the workflow does not have yet. Creating it here keeps the
        // author on the step instead of sending them to the variables tab and back.
        const ensureVariable = (key: string, label: string): void => {
            const existingVars = values.workflow.variables ?? []
            if (existingVars.some((v) => v.key === key)) {
                return
            }
            workflowLogic(props).actions.setWorkflowInfo({
                variables: [...existingVars, { key, label, type: 'string' as const, default: '' }],
            })
        }

        const updateVariable = (key: string, patch: Record<string, unknown>): void => {
            const existingVars = values.workflow.variables ?? []
            workflowLogic(props).actions.setWorkflowInfo({
                variables: existingVars.map((v) => (v.key === key ? { ...v, ...patch } : v)),
            })
        }

        return {
            setSelectedActionId: () => {
                const selectedNode = values.selectedNode
                if (selectedNode) {
                    const mappings = normalizeOutputVariable(selectedNode.data.output_variable)
                    if (isAiTaskAction(selectedNode.data) && !values.isViewOnly) {
                        const rows = toKeyRows(
                            mappings,
                            new Set([
                                ...keysOtherStepsWrite(values.workflow, selectedNode.data.id),
                                ...(values.workflow.variables ?? []).map((variable) => variable.key),
                            ])
                        )
                        actions.initMappings(rows)
                        if (!objectsEqual(rows, mappings)) {
                            rows.forEach((row) => row.key && ensureVariable(row.key, row.key))
                            persistMappings(rows)
                        }
                    } else {
                        actions.initMappings(mappings)
                    }
                    actions.loadSuggestions({})
                }
            },
            setMappings: ({ mappings }) => {
                persistMappings(mappings)
            },
            updateMappingResultPath: () => {
                persistMappings(values.mappings)
                actions.triggerShake()
            },
            setMappingVariable: ({ key }) => {
                if (key) {
                    ensureVariable(key, key)
                }
                persistMappings(values.mappings)
            },
            setAgentField: ({ index, name }) => {
                const row = values.mappings[index]
                const variables = values.workflow.variables ?? []
                const otherStepsKeys = keysOtherStepsWrite(values.workflow, values.selectedNode?.data.id)
                if (
                    !row ||
                    !name ||
                    name === row.key ||
                    isRefusedKey(
                        name,
                        index,
                        values.mappings,
                        variables,
                        otherStepsKeys,
                        keysOtherStepsRead(values.workflow, values.selectedNode?.data.id, row?.key)
                    )
                ) {
                    return
                }
                if (row.key && variables.some((variable) => variable.key === row.key)) {
                    workflowLogic(props).actions.setWorkflowInfo({
                        variables: renameVariable(variables, row.key, name),
                    })
                } else {
                    ensureVariable(name, name)
                }
                const updated = [...values.mappings]
                updated[index] = BUILT_IN_RESULT_PATHS.has(row.result_path)
                    ? { ...row, key: name }
                    : { ...row, key: name, result_path: `output.${name}` }
                actions.setMappings(updated)
            },
            setVariableType: ({ key, type }) => updateVariable(key, { type }),
            setVariableDescription: ({ key, description }) => updateVariable(key, { description }),
            addMapping: () => {
                persistMappings(values.mappings)
            },
            removeMapping: () => {
                persistMappings(values.mappings)
            },
            selectPath: ({ path }) => {
                if (values.mappings.length <= 1) {
                    if (values.mappings.length === 0) {
                        actions.setMappings([{ key: '', result_path: path }])
                    } else {
                        const updated = [...values.mappings]
                        updated[0] = { ...updated[0], result_path: path }
                        actions.setMappings(updated)
                    }
                }
                // If ≥2 mappings, pendingPath is already set by the reducer
            },
            assignPendingPathToMapping: ({ index, path }) => {
                const updated = [...values.mappings]
                updated[index] = { ...updated[index], result_path: path }
                actions.setMappings(updated)
            },
            triggerShake: () => {
                if (!values.shakePickButton) {
                    actions.setShakePickButton(true)
                    setTimeout(() => actions.setShakePickButton(false), 1000)
                }
            },
            applySuggestion: ({ suggestion }) => {
                actions.setMappings([...values.mappings, { key: suggestion.key, result_path: suggestion.result_path }])
                ensureVariable(suggestion.key, suggestion.label)
            },
            runOutputTest: async () => {
                const { selectedNode, workflow, hogFunctionTemplatesById } = values
                if (!selectedNode) {
                    return
                }

                actions.setTestLoading(true)
                actions.setTestError(null)
                actions.setTestResultData(null)

                try {
                    const sampleGlobals = values.sampleGlobals ?? createExampleEvent(workflow.team_id, workflow.name)

                    const variableDefaults =
                        workflow.variables?.reduce(
                            (acc: Record<string, any>, v) => {
                                acc[v.key] = v.default
                                return acc
                            },
                            {} as Record<string, any>
                        ) ?? {}

                    const globals = {
                        ...sampleGlobals,
                        variables: {
                            ...variableDefaults,
                            ...values.accumulatedVariables,
                        },
                    }

                    // oxlint-disable-next-line react-doctor/no-json-parse-stringify-clone
                    const config = sanitizeWorkflow(JSON.parse(JSON.stringify(workflow)), hogFunctionTemplatesById)

                    // Strip output_variable from the current action so the backend
                    // only executes the step and returns the raw result without
                    // trying to store it in variables (which can hit the 5KB limit).
                    const currentAction = config.actions?.find((a: any) => a.id === selectedNode.data.id)
                    if (currentAction) {
                        delete currentAction.output_variable
                    }

                    const result: HogflowTestResult = await api.hogFlows.createTestInvocation(workflow.id, {
                        configuration: config,
                        globals,
                        mock_async_functions: false,
                        current_action_id: selectedNode.data.id,
                    })
                    reportEmailTest(workflow, selectedNode.data.id, result)

                    if (result.execResult != null) {
                        actions.setTestResultData(result.execResult)
                    }

                    if (result.status === 'error') {
                        actions.setTestError(result.errors?.join(', ') || 'Test execution failed')
                    } else if (result.execResult == null) {
                        actions.setTestError('Test succeeded but no response data was returned.')
                    }
                } catch (e: any) {
                    if (e?.data) {
                        actions.setTestError(JSON.stringify(e.data, null, 2))
                    } else {
                        actions.setTestError(e?.detail || e?.message || 'Failed to run test')
                    }
                } finally {
                    actions.setTestLoading(false)
                }
            },
        }
    }),
])
