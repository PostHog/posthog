import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { HogFlowInvocationApi } from '../../../generated/api.schemas'
import { workflowLogic } from '../../workflowLogic'
import { hogFlowEditorLogic } from '../hogFlowEditorLogic'
import { HogFlowAction, HogFlowActionNode } from '../types'
import { hogFlowOutputMappingLogic, normalizeOutputVariable } from './hogFlowOutputMappingLogic'

const makeActionNode = (id: string, outputVariable?: HogFlowAction['output_variable']): HogFlowActionNode => ({
    id,
    type: 'hogFlowAction',
    position: { x: 0, y: 0 },
    data: {
        id,
        type: 'function',
        name: 'Test action',
        description: '',
        created_at: 0,
        updated_at: 0,
        config: {} as any,
        ...(outputVariable !== undefined ? { output_variable: outputVariable } : {}),
    } as HogFlowAction,
})

describe('hogFlowOutputMappingLogic', () => {
    describe('normalizeOutputVariable', () => {
        it.each([
            { description: 'null', raw: null, expected: [] },
            { description: 'undefined', raw: undefined, expected: [] },
            {
                description: 'single object with key',
                raw: { key: 'myVar', result_path: 'body.id' },
                expected: [{ key: 'myVar', result_path: 'body.id', spread: undefined }],
            },
            {
                description: 'single object with key and spread',
                raw: { key: 'myVar', result_path: null, spread: true },
                expected: [{ key: 'myVar', result_path: '', spread: true }],
            },
            {
                description: 'single object without key is treated as empty',
                raw: { key: '', result_path: 'body.id' },
                expected: [],
            },
            {
                description: 'array of mappings',
                raw: [
                    { key: 'a', result_path: 'body.a' },
                    { key: 'b', result_path: null },
                ],
                expected: [
                    { key: 'a', result_path: 'body.a', spread: undefined },
                    { key: 'b', result_path: '', spread: undefined },
                ],
            },
            {
                description: 'array with spread flags',
                raw: [
                    { key: 'x', result_path: null, spread: true },
                    { key: 'y', result_path: 'foo', spread: false },
                ],
                expected: [
                    { key: 'x', result_path: '', spread: true },
                    { key: 'y', result_path: 'foo', spread: false },
                ],
            },
        ])('returns $expected given $description', ({ raw, expected }) => {
            expect(normalizeOutputVariable(raw as HogFlowAction['output_variable'])).toEqual(expected)
        })
    })

    describe('logic', () => {
        let logic: ReturnType<typeof hogFlowOutputMappingLogic.build>
        let editorLogic: ReturnType<typeof hogFlowEditorLogic.build>
        let wfLogic: ReturnType<typeof workflowLogic.build>
        const WORKFLOW_ID = 'test-workflow'

        beforeEach(() => {
            useMocks({
                get: {
                    '/api/environments/:team_id/hog_flows/:id/': {
                        id: WORKFLOW_ID,
                        name: 'Test workflow',
                        actions: [],
                        edges: [],
                        variables: [],
                        version: 1,
                        status: 'draft',
                        exit_condition: 'exit_only_at_end',
                        team_id: 1,
                        created_at: '',
                        updated_at: '',
                    },
                    '/api/environments/:team_id/messaging_categories/': { results: [], count: 0 },
                    '/api/projects/:team_id/hog_function_templates/': { results: [], count: 0 },
                },
            })
            initKeaTests()

            wfLogic = workflowLogic({ id: WORKFLOW_ID })
            wfLogic.mount()

            editorLogic = hogFlowEditorLogic({ id: WORKFLOW_ID })
            editorLogic.mount()

            logic = hogFlowOutputMappingLogic({ id: WORKFLOW_ID })
            logic.mount()
        })

        describe('initial state', () => {
            it('starts with empty mappings and null pendingPath', () => {
                expect(logic.values.mappings).toEqual([])
                expect(logic.values.pendingPath).toBeNull()
                expect(logic.values.testError).toBeNull()
                expect(logic.values.testResultData).toBeNull()
            })
        })

        describe('setSelectedActionId resets', () => {
            it('clears mappings, pendingPath, testError and testResultData', async () => {
                logic.actions.setMappings([{ key: 'foo', result_path: 'bar' }])
                logic.actions.setTestError('some error')
                logic.actions.setTestResultData({ some: 'data' })

                // Set pendingPath by using 2+ mappings then selectPath
                logic.actions.initMappings([
                    { key: 'a', result_path: 'x' },
                    { key: 'b', result_path: 'y' },
                ])
                logic.actions.selectPath('event.properties.foo')
                expect(logic.values.pendingPath).toBe('event.properties.foo')

                await expectLogic(logic, () => {
                    logic.actions.setSelectedActionId('new-action-id')
                }).toMatchValues({
                    mappings: [],
                    pendingPath: null,
                    testError: null,
                    testResultData: null,
                })
            })

            it('initializes mappings from selectedNode when action has a single mapping', async () => {
                const node = makeActionNode('action-1', { key: 'myVar', result_path: 'body.id' })

                // Populate the editor's node list synchronously, then select the node
                await expectLogic(editorLogic, () => {
                    editorLogic.actions.setNodesRaw([node])
                    editorLogic.actions.setSelectedNodeId('action-1')
                }).toMatchValues({
                    selectedNode: node,
                })

                await expectLogic(logic, () => {
                    logic.actions.setSelectedActionId('action-1')
                })
                    .toDispatchActions(['initMappings'])
                    .toMatchValues({
                        mappings: [{ key: 'myVar', result_path: 'body.id', spread: undefined }],
                    })
            })

            it('initializes empty mappings when selected action has no output_variable', async () => {
                const node = makeActionNode('action-2', null)

                await expectLogic(editorLogic, () => {
                    editorLogic.actions.setNodesRaw([node])
                    editorLogic.actions.setSelectedNodeId('action-2')
                }).toMatchValues({
                    selectedNode: node,
                })

                await expectLogic(logic, () => {
                    logic.actions.setSelectedActionId('action-2')
                })
                    .toDispatchActions(['initMappings'])
                    .toMatchValues({
                        mappings: [],
                    })
            })
        })

        describe('initMappings vs setMappings', () => {
            it('initMappings does NOT trigger persistence', async () => {
                await expectLogic(logic, () => {
                    logic.actions.initMappings([{ key: 'existing', result_path: 'body' }])
                })
                    .toDispatchActions(['initMappings'])
                    .toNotHaveDispatchedActions([
                        (action: any) => action.type === wfLogic.actionCreators.setWorkflowAction('', {} as any).type,
                    ])
                    .toMatchValues({
                        mappings: [{ key: 'existing', result_path: 'body' }],
                    })
            })

            it('setMappings triggers persistence via setWorkflowAction when a node is selected', async () => {
                const node = makeActionNode('action-persist')
                await expectLogic(editorLogic, () => {
                    editorLogic.actions.setNodesRaw([node])
                    editorLogic.actions.setSelectedNodeId('action-persist')
                }).toMatchValues({ selectedNode: node })

                await expectLogic(logic, () => {
                    logic.actions.setMappings([{ key: 'foo', result_path: 'bar' }])
                }).toDispatchActions([
                    (action: any) => action.type === wfLogic.actionCreators.setWorkflowAction('', {} as any).type,
                ])
            })
        })

        describe('persistMappings format (output_variable in workflow)', () => {
            const ACTION_ID = 'persist-format-action'

            // persistMappings calls setWorkflowAction; we capture the output_variable from the
            // dispatched action payload rather than reading from workflowLogic state, because
            // setWorkflowAction only updates actions that already exist in the workflow actions list.
            it.each([
                {
                    description: '0 mappings with keys → output_variable: null',
                    mappings: [{ key: '', result_path: 'body' }],
                    expected: null,
                },
                {
                    description: '1 mapping with key → single object (not array)',
                    mappings: [{ key: 'myVar', result_path: 'body.id' }],
                    expected: { key: 'myVar', result_path: 'body.id' },
                },
                {
                    description: '2 mappings with keys → array',
                    mappings: [
                        { key: 'varA', result_path: 'body.a' },
                        { key: 'varB', result_path: 'body.b' },
                    ],
                    expected: [
                        { key: 'varA', result_path: 'body.a' },
                        { key: 'varB', result_path: 'body.b' },
                    ],
                },
                {
                    description: 'empty keys filtered out: 1 valid key → single object',
                    mappings: [
                        { key: '', result_path: 'body.a' },
                        { key: 'varB', result_path: 'body.b' },
                    ],
                    expected: { key: 'varB', result_path: 'body.b' },
                },
                {
                    description: 'empty result_path persisted as null',
                    mappings: [{ key: 'myVar', result_path: '' }],
                    expected: { key: 'myVar', result_path: null },
                },
                {
                    description: 'spread: true is included',
                    mappings: [{ key: 'myVar', result_path: '', spread: true }],
                    expected: { key: 'myVar', result_path: null, spread: true },
                },
            ])('$description', async ({ mappings, expected }) => {
                const node = makeActionNode(ACTION_ID)
                await expectLogic(editorLogic, () => {
                    editorLogic.actions.setNodesRaw([node])
                    editorLogic.actions.setSelectedNodeId(ACTION_ID)
                }).toMatchValues({ selectedNode: node })

                let capturedOutputVariable: unknown = 'NOT_CAPTURED'
                await expectLogic(logic, () => {
                    logic.actions.setMappings(mappings)
                })
                    .toDispatchActions([
                        (action: any) => {
                            if (action.type === wfLogic.actionCreators.setWorkflowAction('', {} as any).type) {
                                capturedOutputVariable = action.payload.action?.output_variable ?? null
                            }
                            return action.type === wfLogic.actionCreators.setWorkflowAction('', {} as any).type
                        },
                    ])
                    .toFinishAllListeners()

                expect(capturedOutputVariable).toEqual(expected)
            })

            it('does not include spread field when spread is falsy', async () => {
                const node = makeActionNode(ACTION_ID)
                await expectLogic(editorLogic, () => {
                    editorLogic.actions.setNodesRaw([node])
                    editorLogic.actions.setSelectedNodeId(ACTION_ID)
                }).toMatchValues({ selectedNode: node })

                let capturedOutputVariable: any = 'NOT_CAPTURED'
                await expectLogic(logic, () => {
                    logic.actions.setMappings([{ key: 'myVar', result_path: 'x', spread: false }])
                })
                    .toDispatchActions([
                        (action: any) => {
                            if (action.type === wfLogic.actionCreators.setWorkflowAction('', {} as any).type) {
                                capturedOutputVariable = action.payload.action?.output_variable ?? null
                            }
                            return action.type === wfLogic.actionCreators.setWorkflowAction('', {} as any).type
                        },
                    ])
                    .toFinishAllListeners()

                expect(capturedOutputVariable?.spread).toBeUndefined()
            })
        })

        describe('selectPath behavior', () => {
            const ACTION_ID = 'select-path-action'

            beforeEach(async () => {
                const node = makeActionNode(ACTION_ID)
                await expectLogic(editorLogic, () => {
                    editorLogic.actions.setNodesRaw([node])
                    editorLogic.actions.setSelectedNodeId(ACTION_ID)
                }).toMatchValues({ selectedNode: node })
            })

            it('creates a new mapping with the path when there are 0 existing mappings', async () => {
                expect(logic.values.mappings).toHaveLength(0)

                await expectLogic(logic, () => {
                    logic.actions.selectPath('event.properties.email')
                })
                    .toDispatchActions(['setMappings'])
                    .toMatchValues({
                        mappings: [{ key: '', result_path: 'event.properties.email' }],
                    })
            })

            it('sets pendingPath without calling setMappings when there are 2 or more mappings', async () => {
                logic.actions.initMappings([
                    { key: 'a', result_path: 'x' },
                    { key: 'b', result_path: 'y' },
                ])

                await expectLogic(logic, () => {
                    logic.actions.selectPath('event.properties.new')
                })
                    .toNotHaveDispatchedActions(['setMappings'])
                    .toMatchValues({
                        pendingPath: 'event.properties.new',
                        mappings: [
                            { key: 'a', result_path: 'x' },
                            { key: 'b', result_path: 'y' },
                        ],
                    })
            })

            it('updates the first mapping result_path when there is exactly 1 existing mapping', async () => {
                logic.actions.initMappings([{ key: 'myVar', result_path: '' }])

                await expectLogic(logic, () => {
                    logic.actions.selectPath('event.properties.email')
                })
                    .toDispatchActions(['setMappings'])
                    .toFinishAllListeners()
                    .toMatchValues({
                        mappings: [{ key: 'myVar', result_path: 'event.properties.email' }],
                    })
            })
        })

        describe('assignPendingPathToMapping', () => {
            const ACTION_ID = 'assign-path-action'

            beforeEach(async () => {
                const node = makeActionNode(ACTION_ID)
                await expectLogic(editorLogic, () => {
                    editorLogic.actions.setNodesRaw([node])
                    editorLogic.actions.setSelectedNodeId(ACTION_ID)
                }).toMatchValues({ selectedNode: node })
            })

            it('assigns path to the specified mapping index and clears pendingPath', async () => {
                logic.actions.initMappings([
                    { key: 'a', result_path: 'old.path' },
                    { key: 'b', result_path: 'other.path' },
                ])
                // Trigger pendingPath via selectPath (2 mappings - won't call setMappings)
                logic.actions.selectPath('event.properties.new')
                expect(logic.values.pendingPath).toBe('event.properties.new')

                await expectLogic(logic, () => {
                    logic.actions.assignPendingPathToMapping(1, 'event.properties.new')
                })
                    .toDispatchActions(['setMappings'])
                    .toFinishAllListeners()
                    .toMatchValues({
                        pendingPath: null,
                        mappings: [
                            { key: 'a', result_path: 'old.path' },
                            { key: 'b', result_path: 'event.properties.new' },
                        ],
                    })
            })

            it('assigns path to index 0 when first mapping is targeted', async () => {
                logic.actions.initMappings([
                    { key: 'first', result_path: '' },
                    { key: 'second', result_path: '' },
                ])

                await expectLogic(logic, () => {
                    logic.actions.assignPendingPathToMapping(0, 'event.uuid')
                })
                    .toDispatchActions(['setMappings'])
                    .toFinishAllListeners()
                    .toMatchValues({
                        mappings: [
                            { key: 'first', result_path: 'event.uuid' },
                            { key: 'second', result_path: '' },
                        ],
                        pendingPath: null,
                    })
            })
        })

        describe('cancelPendingPath', () => {
            it('clears pendingPath without modifying mappings', async () => {
                logic.actions.initMappings([
                    { key: 'a', result_path: 'x' },
                    { key: 'b', result_path: 'y' },
                ])
                logic.actions.selectPath('event.something')
                expect(logic.values.pendingPath).toBe('event.something')

                await expectLogic(logic, () => {
                    logic.actions.cancelPendingPath()
                }).toMatchValues({
                    pendingPath: null,
                    mappings: [
                        { key: 'a', result_path: 'x' },
                        { key: 'b', result_path: 'y' },
                    ],
                })
            })
        })

        describe('updateMappingResultPath', () => {
            const ACTION_ID = 'update-result-path-action'

            beforeEach(async () => {
                const node = makeActionNode(ACTION_ID)
                await expectLogic(editorLogic, () => {
                    editorLogic.actions.setNodesRaw([node])
                    editorLogic.actions.setSelectedNodeId(ACTION_ID)
                }).toMatchValues({ selectedNode: node })
            })

            it.each([
                {
                    description: 'first mapping (index 0)',
                    index: 0,
                    initial: [
                        { key: 'a', result_path: 'old' },
                        { key: 'b', result_path: 'keep' },
                    ],
                    expected: [
                        { key: 'a', result_path: 'new.path' },
                        { key: 'b', result_path: 'keep' },
                    ],
                },
                {
                    description: 'middle mapping (index 1)',
                    index: 1,
                    initial: [
                        { key: 'a', result_path: 'first' },
                        { key: 'b', result_path: 'second' },
                        { key: 'c', result_path: 'third' },
                    ],
                    expected: [
                        { key: 'a', result_path: 'first' },
                        { key: 'b', result_path: 'new.path' },
                        { key: 'c', result_path: 'third' },
                    ],
                },
            ])('updates $description leaving others unchanged', async ({ index, initial, expected }) => {
                logic.actions.initMappings(initial)

                await expectLogic(logic, () => {
                    logic.actions.updateMappingResultPath(index, 'new.path')
                }).toMatchValues({
                    mappings: expected,
                })
            })
        })

        describe('setMappingVariable', () => {
            it('creates the workflow variable when the name is new, then maps and persists it', async () => {
                const node = makeActionNode('action-new-var')
                // Saving the new variable rebuilds the nodes from the workflow, so the step must be in it.
                wfLogic.actions.setWorkflowInfo({ actions: [node.data] })
                editorLogic.actions.setSelectedNodeId('action-new-var')
                logic.actions.initMappings([{ key: '', result_path: 'output.verdict' }])

                await expectLogic(logic, () => {
                    logic.actions.setMappingVariable(0, 'verdict')
                })
                    .toDispatchActions([
                        (action: any) => action.type === wfLogic.actionCreators.setWorkflowAction('', {} as any).type,
                    ])
                    .toMatchValues({ mappings: [{ key: 'verdict', result_path: 'output.verdict' }] })

                expect(wfLogic.values.workflow.variables).toEqual([
                    { key: 'verdict', label: 'verdict', type: 'string', default: '' },
                ])
            })

            it('drops a pick of a variable another mapping already stores into', async () => {
                logic.actions.initMappings([
                    { key: 'verdict', result_path: 'output.verdict' },
                    { key: '', result_path: 'output.score' },
                ])

                logic.actions.setMappingVariable(1, 'verdict')

                expect(logic.values.mappings).toEqual([
                    { key: 'verdict', result_path: 'output.verdict' },
                    { key: '', result_path: 'output.score' },
                ])
            })

            it('changes the type of the mapped variable in place', async () => {
                wfLogic.actions.setWorkflowInfo({
                    variables: [{ key: 'score', label: 'Score', type: 'string', default: '' }],
                })

                logic.actions.setVariableType('score', 'number')

                expect(wfLogic.values.workflow.variables).toEqual([
                    { key: 'score', label: 'Score', type: 'number', default: '' },
                ])
            })
        })

        describe('setAgentField', () => {
            const selectStep = (id: string, variables: any[]): void => {
                const node = makeActionNode(id)
                wfLogic.actions.setWorkflowInfo({ actions: [node.data], variables })
                editorLogic.actions.setSelectedNodeId(id)
            }

            it('names a new field and creates its variable', async () => {
                selectStep('action-new-field', [])
                logic.actions.initMappings([{ key: '', result_path: '' }])

                logic.actions.setAgentField(0, 'tags')

                expect(logic.values.mappings).toEqual([{ key: 'tags', result_path: 'output.tags' }])
                expect(wfLogic.values.workflow.variables).toEqual([
                    { key: 'tags', label: 'tags', type: 'string', default: '' },
                ])
            })

            const aiTask = (id: string, outputVariable: HogFlowAction['output_variable']): HogFlowAction =>
                ({
                    ...makeActionNode(id, outputVariable).data,
                    config: { template_id: 'template-posthog-create-task', inputs: {} },
                }) as HogFlowAction
            const openAiTask = async (
                rows: HogFlowAction['output_variable'],
                variables: any[],
                otherActions: HogFlowAction[] = []
            ): Promise<void> => {
                await expectLogic(wfLogic).toFinishAllListeners()
                wfLogic.actions.setWorkflowInfo({ actions: [aiTask('ai-step', rows), ...otherActions], variables })
                editorLogic.actions.setSelectedNodeId('ai-step')
                logic.actions.setSelectedActionId('ai-step')
            }
            const savedRows = (): any =>
                wfLogic.values.workflow.actions.find((a) => a.id === 'ai-step')?.output_variable

            it.each([
                ['an agent field', 'output.score', { key: 'rating', result_path: 'output.rating', spread: true }],
                // A row reading into an agent field named like the built-in's key does not tie the built-in down.
                ['a built-in result', 'final_message', { key: 'rating', result_path: 'final_message', spread: true }],
            ])('renames the key of %s together with its variable', async (_case, path, renamed) => {
                await openAiTask(
                    [
                        { key: 'score', result_path: path, spread: true },
                        { key: 'links', result_path: 'pr_urls' },
                        ...(path === 'final_message'
                            ? [
                                  { key: 'report', result_path: 'output.score' },
                                  { key: 'score_detail', result_path: 'output.score.detail' },
                              ]
                            : []),
                    ],
                    [{ key: 'score', label: 'score', type: 'number', default: '', description: '1-5' }]
                )

                logic.actions.setAgentField(0, 'rating')

                expect(savedRows().find((row: any) => row.key === 'rating')).toEqual(renamed)
                expect(wfLogic.values.workflow.variables?.find((v) => v.key === 'rating')).toEqual({
                    key: 'rating',
                    label: 'rating',
                    type: 'number',
                    default: '',
                    description: '1-5',
                })
                expect(wfLogic.values.workflow.variables?.some((v) => v.key === 'score')).toBe(false)
            })

            it.each([
                ['a new key another row already uses', 6, 'summary'],
                ['a new key named after a variable another step writes', 6, 'owner'],
                ['a new key the task result reserves', 6, 'ci_status'],
                ['an empty name on a saved key', 3, ''],
                ['a rename onto an existing variable', 3, 'notes'],
                ['a rename of a key another step also writes', 1, 'rating'],
                ['a rename of a key another row reads into', 0, 'brief'],
            ])('refuses %s and leaves the saved step alone', async (_case, index, name) => {
                const rows = [
                    { key: 'summary', result_path: 'output.summary' },
                    { key: 'score', result_path: 'output.score' },
                    { key: 'detail', result_path: 'output.summary.detail' },
                    { key: 'plain', result_path: 'output.plain' },
                    { key: 'final_message', result_path: 'final_message' },
                    { key: 'pr_urls', result_path: 'pr_urls' },
                ]
                const variables = [...rows.map((row) => row.key), 'notes', 'owner'].map((key) => ({
                    key,
                    label: key,
                    type: 'string',
                    default: '',
                }))
                await openAiTask(rows, variables, [
                    makeActionNode('other-step', [
                        { key: 'owner', result_path: 'body.owner' },
                        { key: 'score', result_path: 'body.score' },
                    ]).data,
                ])
                logic.actions.addMapping()

                logic.actions.setAgentField(index, name)

                expect(savedRows()).toEqual(rows)
                expect(wfLogic.values.workflow.variables).toEqual(variables)
            })

            it('adds no built-in rows next to a mapping of the whole result', async () => {
                await openAiTask(
                    [{ key: 'task', result_path: '' }],
                    [{ key: 'task', label: 'task', type: 'json', default: '' }]
                )

                expect(savedRows()).toEqual([{ key: 'task', result_path: '' }])
            })

            it('reads bracket paths like dot paths, though the engine asks only for `output.<field>`', async () => {
                await openAiTask(
                    [
                        { key: 'links', result_path: '["pr_urls"]' },
                        { key: 'details', result_path: '["output"].details' },
                        { key: 'score', result_path: 'output.details.score' },
                        { key: 'final_message', result_path: 'final_message' },
                    ],
                    ['links', 'details', 'score', 'final_message'].map((key) => ({
                        key,
                        label: key,
                        type: 'string',
                        default: '',
                    }))
                )

                expect(savedRows()).toEqual([
                    { key: 'links', result_path: '["pr_urls"]' },
                    { key: 'details', result_path: 'output.details' },
                    { key: 'score', result_path: 'output.score' },
                    { key: 'final_message', result_path: 'final_message' },
                ])
            })

            it('turns old rows into key rows and adds the built-in results when an AI task step opens', async () => {
                const variable = (key: string): Record<string, string> => ({
                    key,
                    label: key,
                    type: 'string',
                    default: '',
                })
                await expectLogic(wfLogic).toFinishAllListeners()
                wfLogic.actions.setWorkflowInfo({
                    actions: [
                        aiTask('first-task', [{ key: 'pr_urls', result_path: 'pr_urls' }]),
                        aiTask('weekly-report', [
                            { key: 'report_dates', result_path: 'final_message.dates', spread: true },
                            { key: 'report_dates', result_path: 'final_message.date_range' },
                            { key: 'period', result_path: '["final_message"].period' },
                            { key: 'grade', result_path: 'output.missing.grade' },
                            { key: 'grade', result_path: 'output.grade', spread: true },
                            { key: 'triage_summary', result_path: 'output.summary', spread: true },
                            { key: 'task_run_id', result_path: 'run_id' },
                            { key: 'run', result_path: '["run_id"]' },
                            { key: 'agent_output', result_path: 'output' },
                            { key: 'report', result_path: 'output.details' },
                            { key: 'report_score', result_path: 'output.details.score' },
                            { key: 'risk_score', result_path: 'output.missing.score' },
                            { key: 'task_final_message', result_path: 'final_message' },
                        ]),
                    ],
                    variables: [
                        'pr_urls',
                        'pr_urls_2',
                        'report_dates',
                        'period',
                        'grade',
                        'triage_summary',
                        'task_final_message',
                        'task_run_id',
                        'run',
                        'agent_output',
                        'report',
                        'report_score',
                        'risk_score',
                    ].map(variable) as any,
                })
                editorLogic.actions.setSelectedNodeId('weekly-report')

                logic.actions.setSelectedActionId('weekly-report')

                expect(wfLogic.values.workflow.actions.find((a) => a.id === 'weekly-report')?.output_variable).toEqual([
                    { key: 'report_dates', result_path: 'output.report_dates' },
                    { key: 'period', result_path: 'output.period' },
                    { key: 'grade', result_path: 'output.grade', spread: true },
                    { key: 'triage_summary', result_path: 'output.triage_summary', spread: true },
                    { key: 'task_run_id', result_path: 'run_id' },
                    { key: 'run', result_path: '["run_id"]' },
                    { key: 'agent_output', result_path: 'output' },
                    { key: 'report', result_path: 'output.details' },
                    { key: 'report_score', result_path: 'output.details.score' },
                    { key: 'risk_score', result_path: 'output.risk_score' },
                    { key: 'task_final_message', result_path: 'final_message' },
                    { key: 'pr_urls_3', result_path: 'pr_urls' },
                ])
                expect(wfLogic.values.workflow.variables?.map((v) => v.key)).toEqual([
                    'pr_urls',
                    'pr_urls_2',
                    'report_dates',
                    'period',
                    'grade',
                    'triage_summary',
                    'task_final_message',
                    'task_run_id',
                    'run',
                    'agent_output',
                    'report',
                    'report_score',
                    'risk_score',
                    'pr_urls_3',
                ])
            })
        })

        describe('addMapping and removeMapping', () => {
            it('addMapping appends an empty mapping to the existing list', async () => {
                logic.actions.initMappings([{ key: 'existing', result_path: 'x' }])

                await expectLogic(logic, () => {
                    logic.actions.addMapping()
                }).toMatchValues({
                    mappings: [
                        { key: 'existing', result_path: 'x' },
                        { key: '', result_path: '' },
                    ],
                })
            })

            it('removeMapping removes the mapping at the specified index', async () => {
                logic.actions.initMappings([
                    { key: 'a', result_path: 'x' },
                    { key: 'b', result_path: 'y' },
                    { key: 'c', result_path: 'z' },
                ])

                await expectLogic(logic, () => {
                    logic.actions.removeMapping(1)
                }).toMatchValues({
                    mappings: [
                        { key: 'a', result_path: 'x' },
                        { key: 'c', result_path: 'z' },
                    ],
                })
            })
        })

        describe('testError and testResultData', () => {
            it.each([
                { description: 'string error message', error: 'something went wrong' },
                { description: 'null to clear error', error: null },
            ])('setTestError stores $description', async ({ error }) => {
                await expectLogic(logic, () => {
                    logic.actions.setTestError(error)
                }).toMatchValues({
                    testError: error,
                })
            })

            it('setTestResultData updates testResultData', async () => {
                const data = { key: 'value', nested: { count: 42 } }

                await expectLogic(logic, () => {
                    logic.actions.setTestResultData(data)
                }).toMatchValues({
                    testResultData: data,
                })
            })
        })

        describe('selectedAction selector', () => {
            it('returns null when no node is selected', () => {
                expect(logic.values.selectedAction).toBeNull()
            })

            it('returns the data of the currently selected node', async () => {
                const node = makeActionNode('sel-action', { key: 'myVar', result_path: 'body' })

                await expectLogic(editorLogic, () => {
                    editorLogic.actions.setNodesRaw([node])
                    editorLogic.actions.setSelectedNodeId('sel-action')
                }).toMatchValues({ selectedNode: node })

                await expectLogic(logic).toMatchValues({
                    selectedAction: node.data,
                })
            })
        })

        describe('runOutputTest', () => {
            it('reports the test email a run of the step sent', async () => {
                const email = {
                    ...makeActionNode('email').data,
                    type: 'function_email',
                    config: { inputs: {} },
                } as HogFlowAction
                const node = { ...makeActionNode('email'), data: email }
                const submitted: HogFlowInvocationApi[] = []
                useMocks({
                    post: {
                        '/api/environments/:team_id/hog_flows/:id/invocations': async ({ request }) => {
                            submitted.push((await request.json()) as HogFlowInvocationApi)
                            return [
                                200,
                                {
                                    status: 'success',
                                    logs: [],
                                    nextActionId: null,
                                    execResult: {},
                                    emailSendResult: { status: 'accepted' },
                                },
                            ]
                        },
                    },
                })
                const capture = jest.spyOn(posthog, 'capture')
                await expectLogic(wfLogic).toFinishAllListeners()
                wfLogic.actions.setWorkflowValues({ actions: [email] })
                editorLogic.actions.setNodesRaw([node])
                editorLogic.actions.setSelectedNodeId('email')

                await expectLogic(logic, () => logic.actions.runOutputTest()).toFinishAllListeners()

                expect(logic.values.testError).toBeNull()
                expect(submitted.map((body) => [body.current_action_id, body.mock_async_functions])).toEqual([
                    ['email', false],
                ])
                expect(capture.mock.calls.filter(([event]) => event === 'workflows test email sent')).toEqual([
                    ['workflows test email sent', { step_type: 'function_email', sender_kind: 'own_domain' }],
                ])
            })
        })
    })
})
