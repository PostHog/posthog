import { FixtureHogFlowBuilder } from '~/cdp/_tests/builders/hogflow.builder'
import { createHogExecutionGlobals } from '~/cdp/_tests/fixtures'
import { HogFlow } from '~/cdp/schema/hogflow'
import { convertToHogFunctionFilterGlobal } from '~/cdp/utils/hog-function-filtering'

import { HogFlowExecutorService, createHogFlowInvocation } from './hogflow-executor.service'

describe('HogFlow variable defaults and trigger consistency', () => {
    // Compiled from: event = 'survey sent' and properties.$survey_id = variables.csat_survey_id
    const SURVEY_VARIABLE_BYTECODE = [
        '_H',
        1,
        32,
        'csat_survey_id',
        32,
        'variables',
        1,
        2,
        32,
        '$survey_id',
        32,
        'properties',
        1,
        2,
        11,
        32,
        'survey sent',
        32,
        'event',
        1,
        1,
        11,
        3,
        2,
    ]

    const buildSurveyFlow = (defaultSurveyId: string): HogFlow => {
        const hogFlow = new FixtureHogFlowBuilder()
            .withWorkflow({
                actions: {
                    trigger: {
                        type: 'trigger',
                        config: {
                            type: 'event',
                            filters: {
                                events: [{ id: 'survey sent', name: 'Survey sent', type: 'events' }],
                                properties: [
                                    {
                                        key: '$survey_id',
                                        type: 'event',
                                        value: '{variables.csat_survey_id}',
                                        operator: 'exact',
                                    },
                                ],
                                bytecode: SURVEY_VARIABLE_BYTECODE,
                            },
                        } as any,
                    },
                    exit: { type: 'exit', config: {} },
                },
                edges: [{ from: 'trigger', to: 'exit', type: 'continue' }],
            })
            .build()
        hogFlow.exit_condition = 'exit_on_trigger_not_matched'
        hogFlow.variables = [
            { key: 'csat_survey_id', type: 'string', default: defaultSurveyId, label: 'CSAT survey ID' },
        ]
        return hogFlow
    }

    describe('createHogFlowInvocation variable defaults', () => {
        it('preserves empty string, false, and 0 defaults while normalizing null/undefined to null', () => {
            const hogFlow = new FixtureHogFlowBuilder()
                .withWorkflow({
                    actions: {
                        trigger: { type: 'trigger', config: { type: 'event', filters: {} } },
                        exit: { type: 'exit', config: {} },
                    },
                    edges: [{ from: 'trigger', to: 'exit', type: 'continue' }],
                })
                .build()

            hogFlow.variables = [
                { key: 'empty_str', type: 'string', default: '', label: 'Empty string' },
                { key: 'bool_false', type: 'boolean', default: false, label: 'Boolean false' },
                { key: 'num_zero', type: 'number', default: 0, label: 'Number zero' },
                { key: 'explicit_null', type: 'string', default: null, label: 'Explicit null' },
                { key: 'missing_default', type: 'string', label: 'Missing default' },
            ]

            const globals = createHogExecutionGlobals()
            const invocation = createHogFlowInvocation(globals, hogFlow, convertToHogFunctionFilterGlobal(globals))

            expect(invocation.state.variables).toEqual({
                empty_str: '',
                bool_false: false,
                num_zero: 0,
                explicit_null: null,
                missing_default: null,
            })
        })

        it('overrides defaults with explicit runtime variables including null, empty string, false, and 0', () => {
            const hogFlow = new FixtureHogFlowBuilder()
                .withWorkflow({
                    actions: {
                        trigger: { type: 'trigger', config: { type: 'event', filters: {} } },
                        exit: { type: 'exit', config: {} },
                    },
                    edges: [{ from: 'trigger', to: 'exit', type: 'continue' }],
                })
                .build()

            hogFlow.variables = [
                { key: 'to_null', type: 'string', default: 'initial', label: 'To null' },
                { key: 'to_empty', type: 'string', default: 'initial', label: 'To empty' },
                { key: 'to_false', type: 'boolean', default: true, label: 'To false' },
                { key: 'to_zero', type: 'number', default: 42, label: 'To zero' },
                { key: 'kept_default', type: 'string', default: '', label: 'Kept default' },
            ]

            const globals = createHogExecutionGlobals({
                variables: {
                    to_null: null,
                    to_empty: '',
                    to_false: false,
                    to_zero: 0,
                },
            })
            const invocation = createHogFlowInvocation(globals, hogFlow, convertToHogFunctionFilterGlobal(globals))

            expect(invocation.state.variables).toEqual({
                to_null: null,
                to_empty: '',
                to_false: false,
                to_zero: 0,
                kept_default: '',
            })
        })
    })

    describe('enrollment and exit_on_trigger_not_matched consistency', () => {
        const createExecutor = (): HogFlowExecutorService =>
            new HogFlowExecutorService({} as any, {} as any, {} as any, {} as any, {} as any, null)

        it('uses consistent empty-string default between enrollment and shouldExitEarly', async () => {
            const hogFlow = buildSurveyFlow('')
            const executor = createExecutor()

            const globals = createHogExecutionGlobals({
                event: {
                    uuid: 'uuid-1',
                    event: 'survey sent',
                    distinct_id: 'distinct-1',
                    elements_chain: '',
                    timestamp: new Date().toISOString(),
                    url: '',
                    properties: { $survey_id: '' },
                },
            })

            const { invocations } = await executor.buildHogFlowInvocations([hogFlow], globals)
            expect(invocations).toHaveLength(1)
            expect(invocations[0].state.variables).toEqual({ csat_survey_id: '' })

            const result = await executor.execute(invocations[0])
            expect(result.finished).toBe(true)
            expect(result.metrics.map((m) => m.metric_name)).not.toContain('early_exit')
        })

        it('does not enroll or exit-match a missing $survey_id when csat_survey_id default is empty string', async () => {
            const hogFlow = buildSurveyFlow('')
            const executor = createExecutor()

            const globals = createHogExecutionGlobals({
                event: {
                    uuid: 'uuid-2',
                    event: 'survey sent',
                    distinct_id: 'distinct-1',
                    elements_chain: '',
                    timestamp: new Date().toISOString(),
                    url: '',
                    properties: {},
                },
            })

            const { invocations } = await executor.buildHogFlowInvocations([hogFlow], globals)
            expect(invocations).toHaveLength(0)

            const invocation = createHogFlowInvocation(globals, hogFlow, convertToHogFunctionFilterGlobal(globals))
            expect(invocation.state.variables).toEqual({ csat_survey_id: '' })

            const result = await executor.execute(invocation)
            expect(result.finished).toBe(true)
            expect(result.metrics.map((m) => m.metric_name)).toContain('early_exit')
        })
    })
})
