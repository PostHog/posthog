import { register } from 'prom-client'

import { DEFAULT_TIMEOUT_MS } from '@posthog/hogvm'

import { defaultConfig } from '~/common/config/config'
import { logger } from '~/common/utils/logger'

import { ClickHouseTimestamp, ProjectId, RawClickHouseEvent } from '../../types'
import { HOG_FILTERS_EXAMPLES } from '../_tests/examples'
import { createHogExecutionGlobals } from '../_tests/fixtures'
import { requireHogvmNodeModule } from '../hog-transformations/rust-vm'
import { HogFunctionFilterGlobals, HogFunctionInvocationGlobals, HogFunctionType } from '../types'
import {
    convertClickhouseRawEventToFilterGlobals,
    convertToHogFunctionFilterGlobal,
    filterFunctionInstrumented,
} from './hog-function-filtering'

describe('hog-function-filtering', () => {
    describe('convertToHogFunctionFilterGlobal', () => {
        it('should correctly map groups to response including empty group indexes', () => {
            const globals: HogFunctionInvocationGlobals = {
                project: {
                    id: 1,
                    name: 'Test Project',
                    url: 'http://example.com',
                },
                event: {
                    uuid: 'event_uuid',
                    event: 'test_event',
                    distinct_id: 'user_123',
                    properties: {},
                    elements_chain: '',
                    timestamp: '2025-01-01T00:00:00.000Z',
                    url: 'http://example.com/event',
                },
                person: {
                    id: 'person_123',
                    properties: {},
                    name: 'Test User',
                    url: 'http://example.com/person',
                },
                groups: {
                    organization: {
                        id: 'org_123',
                        type: 'organization',
                        index: 0,
                        properties: { name: 'Acme Corp' },
                        url: 'http://example.com/org',
                    },
                    project: {
                        id: 'proj_456',
                        type: 'project',
                        index: 1,
                        properties: { name: 'Project X' },
                        url: 'http://example.com/project',
                    },
                },
            }

            const response = convertToHogFunctionFilterGlobal(globals)

            expect(response).toMatchInlineSnapshot(`
                {
                  "$group_0": "org_123",
                  "$group_1": "proj_456",
                  "$group_2": null,
                  "$group_3": null,
                  "$group_4": null,
                  "distinct_id": "user_123",
                  "elements_chain": "",
                  "elements_chain_elements": [],
                  "elements_chain_href": "",
                  "elements_chain_ids": [],
                  "elements_chain_texts": [],
                  "event": "test_event",
                  "group_0": {
                    "properties": {
                      "name": "Acme Corp",
                    },
                  },
                  "group_1": {
                    "properties": {
                      "name": "Project X",
                    },
                  },
                  "group_2": {
                    "properties": {},
                  },
                  "group_3": {
                    "properties": {},
                  },
                  "group_4": {
                    "properties": {},
                  },
                  "pdi": {
                    "distinct_id": "user_123",
                    "person": {
                      "id": "person_123",
                      "properties": {},
                    },
                    "person_id": "person_123",
                  },
                  "person": {
                    "id": "person_123",
                    "properties": {},
                  },
                  "properties": {},
                  "timestamp": "2025-01-01T00:00:00.000Z",
                  "uuid": "event_uuid",
                  "variables": {},
                }
            `)
        })
    })
    describe('convertClickhouseRawEventToFilterGlobals', () => {
        it('should convert RawClickHouseEvent to HogFunctionFilterGlobals with basic event data', () => {
            const rawEvent: RawClickHouseEvent = {
                uuid: 'event_uuid',
                event: 'test_event',
                team_id: 1,
                distinct_id: 'user_123',
                project_id: 1 as ProjectId,
                timestamp: '2025-01-01T00:00:00.000Z' as ClickHouseTimestamp,
                created_at: '2025-01-01T00:00:00.000Z' as ClickHouseTimestamp,
                properties: JSON.stringify({ test_prop: 'test_value' }),
                elements_chain: 'a:href="https://example.com"',
                person_mode: 'full',
                historical_migration: false,
            }

            const result = convertClickhouseRawEventToFilterGlobals(rawEvent)

            expect(result.event).toBe('test_event')
            expect(result.distinct_id).toBe('user_123')
            expect(result.timestamp).toBe('2025-01-01T00:00:00.000Z')
            expect(result.properties).toEqual({ test_prop: 'test_value' })
            expect(result.elements_chain).toBe('a:href="https://example.com"')
            expect(result.elements_chain_href).toBe('https://example.com')
            expect(result.person).toBeNull()
            expect(result.pdi).toBeNull()
        })

        it('should handle person data when person_id is present', () => {
            const rawEvent: RawClickHouseEvent = {
                uuid: 'event_uuid',
                event: 'test_event',
                team_id: 1,
                distinct_id: 'user_123',
                project_id: 1 as ProjectId,
                timestamp: '2025-01-01T00:00:00.000Z' as ClickHouseTimestamp,
                created_at: '2025-01-01T00:00:00.000Z' as ClickHouseTimestamp,
                properties: JSON.stringify({}),
                elements_chain: '',
                person_id: 'person_123',
                person_properties: JSON.stringify({ name: 'John Doe' }),
                person_mode: 'full',
                historical_migration: false,
            }

            const result = convertClickhouseRawEventToFilterGlobals(rawEvent)

            expect(result.person).toEqual({
                id: 'person_123',
                properties: { name: 'John Doe' },
            })
            expect(result.pdi).toEqual({
                distinct_id: 'user_123',
                person_id: 'person_123',
                person: {
                    id: 'person_123',
                    properties: { name: 'John Doe' },
                },
            })
        })

        it('should handle group data from RawClickHouseEvent', () => {
            const rawEvent: RawClickHouseEvent = {
                uuid: 'event_uuid',
                event: 'test_event',
                team_id: 1,
                distinct_id: 'user_123',
                project_id: 1 as ProjectId,
                timestamp: '2025-01-01T00:00:00.000Z' as ClickHouseTimestamp,
                created_at: '2025-01-01T00:00:00.000Z' as ClickHouseTimestamp,
                properties: JSON.stringify({ $group_0: 'org_123', $group_1: 'proj_456' }),
                elements_chain: '',
                group0_properties: JSON.stringify({ name: 'Acme Corp' }),
                group1_properties: JSON.stringify({ name: 'Project X' }),
                person_mode: 'full',
                historical_migration: false,
            }

            const result = convertClickhouseRawEventToFilterGlobals(rawEvent)

            expect(result.$group_0).toBe('org_123')
            expect(result.$group_1).toBe('proj_456')
            expect(result.$group_2).toBeNull()
            expect(result.$group_3).toBeNull()
            expect(result.$group_4).toBeNull()

            expect(result.group_0).toEqual({ properties: { name: 'Acme Corp' } })
            expect(result.group_1).toEqual({ properties: { name: 'Project X' } })
            expect(result.group_2).toEqual({ properties: {} })
            expect(result.group_3).toEqual({ properties: {} })
            expect(result.group_4).toEqual({ properties: {} })
        })

        it('should handle ClickHouse timestamp conversion', () => {
            const rawEvent: RawClickHouseEvent = {
                uuid: 'event_uuid',
                event: 'test_event',
                team_id: 1,
                distinct_id: 'user_123',
                project_id: 1 as ProjectId,
                timestamp: '2025-01-01 00:00:00.000000' as ClickHouseTimestamp,
                created_at: '2025-01-01T00:00:00.000Z' as ClickHouseTimestamp,
                properties: JSON.stringify({}),
                elements_chain: '',
                person_mode: 'full',
                historical_migration: false,
            }

            const result = convertClickhouseRawEventToFilterGlobals(rawEvent)

            expect(result.timestamp).toBe('2025-01-01T00:00:00.000Z')
        })

        it('should handle elements_chain parsing with lazy evaluation', () => {
            const rawEvent: RawClickHouseEvent = {
                uuid: 'event_uuid',
                event: 'test_event',
                team_id: 1,
                distinct_id: 'user_123',
                project_id: 1 as ProjectId,
                timestamp: '2025-01-01T00:00:00.000Z' as ClickHouseTimestamp,
                created_at: '2025-01-01T00:00:00.000Z' as ClickHouseTimestamp,
                properties: JSON.stringify({}),
                elements_chain: 'a:href="https://example.com":text="Click me":attr_id="button1";button',
                person_mode: 'full',
                historical_migration: false,
            }

            const result = convertClickhouseRawEventToFilterGlobals(rawEvent)

            expect(result.elements_chain_href).toBe('https://example.com')
            expect(result.elements_chain_texts).toEqual(['Click me'])
            expect(result.elements_chain_ids).toEqual(['button1'])
            expect(result.elements_chain_elements).toEqual(['a', 'button'])
        })
    })

    describe('Filter error reasons', () => {
        // All three labels, because the fn decides `type` and the call site decides `caller`. A
        // count found by reason alone would still pass if either of those went wrong.
        const errorCount = async (reason: string): Promise<number> => {
            const metric = await register.getSingleMetric('cdp_hog_function_filter_error')?.get()
            // Summed over the class label, which this table does not fix.
            return (metric?.values ?? [])
                .filter(
                    ({ labels }) =>
                        labels.reason === reason &&
                        labels.type === 'destination' &&
                        labels.caller === 'build_hog_function_invocations'
                )
                .reduce((sum, { value }) => sum + value, 0)
        }

        // Without the label, a destination that floods the queue on its own and a filter that
        // trips on some events read as one number.
        it.each([
            ['not_compiled', { bytecode_error: 'Cohort membership cannot be evaluated' }, 'legacy'],
            ['no_bytecode', {}, 'legacy'],
            // filter_test_accounts keeps the bytecode-only shortcut from returning before the VM runs.
            ['vm_error', { bytecode: ['_H', 1, 999], filter_test_accounts: true }, 'legacy'],
            // The same unknown opcode from a filter compiled against an older runtime is our change.
            ['vm_error', { bytecode: ['_H', 1, 999], bytecode_contract: 'older', filter_test_accounts: true }, 'drift'],
        ])('reports %s', async (reason, filters, errorClass) => {
            const before = await errorCount(reason)

            const result = await filterFunctionInstrumented({
                caller: 'build_hog_function_invocations',
                fn: {
                    id: 'test-function',
                    team_id: 1,
                    name: 'Test Function',
                    type: 'destination',
                } as unknown as HogFunctionType,
                filters: filters as HogFunctionType['filters'],
                filterGlobals: { event: '$pageview' } as HogFunctionFilterGlobals,
            })

            expect(result.error).not.toBeUndefined()
            expect(result.errorClass).toBe(errorClass)
            expect(await errorCount(reason)).toBe(before + 1)
        })

        it('still skips the VM for a bytecode-only filter that carries a stamp', async () => {
            // The bytecode is an unknown opcode, so running it would fail. A stamp alone is not a filter.
            const result = await filterFunctionInstrumented({
                caller: 'build_hog_function_invocations',
                fn: {
                    id: 'test-function',
                    team_id: 1,
                    name: 'Test Function',
                    type: 'destination',
                } as unknown as HogFunctionType,
                filters: { bytecode: ['_H', 1, 999], bytecode_contract: 'older' } as HogFunctionType['filters'],
                filterGlobals: { event: '$pageview' } as HogFunctionFilterGlobals,
            })

            expect(result.error).toBeUndefined()
            expect(result.match).toBe(true)
        })
    })

    describe('Pre-filtering on event name', () => {
        let mockHogFunction: HogFunctionType
        let mockFilterGlobals: HogFunctionFilterGlobals

        beforeEach(() => {
            mockHogFunction = {
                id: 'test-function',
                team_id: 1,
                name: 'Test Function',
            } as unknown as HogFunctionType

            mockFilterGlobals = {
                event: '$pageview',
                distinct_id: 'user_123',
                timestamp: '2025-01-01T00:00:00.000Z',
            } as HogFunctionFilterGlobals
        })

        it('should return false and skip bytecode when event does not match specific events', async () => {
            // Filter with only specific event names
            mockHogFunction.filters = {
                events: [{ id: 'change_order_generated', name: 'change_order_generated', type: 'events', order: 0 }],
            }

            // Test with an event that doesn't match any specific event names
            mockFilterGlobals.event = '$pageview'
            const result = await filterFunctionInstrumented({
                caller: 'build_hog_function_invocations',
                fn: mockHogFunction,
                filters: mockHogFunction.filters,
                filterGlobals: mockFilterGlobals,
            })

            expect(result.match).toBe(false)
        })

        it('should return true and execute bytecode when event matches specific event name', async () => {
            mockHogFunction.filters = {
                events: [
                    { id: 'change_order_generated', name: 'change_order_generated', type: 'events', order: 0 },
                    {
                        id: 'project_create_change_order_clicked',
                        name: 'project_create_change_order_clicked',
                        type: 'events',
                        order: 1,
                    },
                ],
                bytecode: ['_H', 1, 29], // Simple bytecode that returns true
            }

            // Test with an event that matches one of the specific events
            mockFilterGlobals.event = 'change_order_generated'
            const result = await filterFunctionInstrumented({
                caller: 'build_hog_function_invocations',
                fn: mockHogFunction,
                filters: mockHogFunction.filters,
                filterGlobals: mockFilterGlobals,
            })
            expect(result.match).toBe(true)
        })

        it('should not run pre-filter when actions are present', async () => {
            mockHogFunction.filters = {
                events: [
                    { id: 'change_order_generated', name: 'change_order_generated', type: 'events', order: 0 },
                    {
                        id: 'project_create_change_order_clicked',
                        name: 'project_create_change_order_clicked',
                        type: 'events',
                        order: 1,
                    },
                ],
                actions: [{ id: 'change_order_generated', name: 'change_order_generated', type: 'actions', order: 0 }],
                bytecode: ['_H', 1, 29], // Simple bytecode that returns true
            }

            mockFilterGlobals.event = 'change_order_generated'
            const result = await filterFunctionInstrumented({
                caller: 'build_hog_function_invocations',
                fn: mockHogFunction,
                filters: mockHogFunction.filters,
                filterGlobals: mockFilterGlobals,
            })
            expect(result.match).toBe(true)
        })

        it('should return true and skip bytecode when no filters are configured', async () => {
            // This is what we actually get in the database when no filters are configured
            mockHogFunction.filters = {
                bytecode: ['_H', 1, 29], // Minimal bytecode that returns true for all events
            }

            const result = await filterFunctionInstrumented({
                caller: 'build_hog_function_invocations',
                fn: mockHogFunction,
                filters: mockHogFunction.filters,
                filterGlobals: mockFilterGlobals,
            })

            // Should return true immediately without executing bytecode (optimization instead of running bytecode)
            expect(result.match).toBe(true)
        })

        it('should execute bytecode when properties filters are present', async () => {
            // Real database scenario with properties filters
            mockHogFunction.filters = {
                events: [{ id: '$pageview', name: '$pageview', type: 'events', order: 0 }],
                properties: [{ key: '$browser', type: 'event', value: 'is_set', operator: 'is_set' }],
                filter_test_accounts: true,
                bytecode: ['_H', 1, 29], // Simple bytecode that returns true
            }

            const result = await filterFunctionInstrumented({
                caller: 'build_hog_function_invocations',
                fn: mockHogFunction,
                filters: mockHogFunction.filters,
                filterGlobals: mockFilterGlobals,
            })

            // Should execute bytecode because properties filters are present
            expect(result.match).toBe(true)
        })

        describe('SQL date comparison trigger filter', () => {
            // Regression: a hand-written SQL trigger filter like `timestamp > toDateTime('2024-01-01')`
            // only wraps the RHS in toDateTime, so the VM compares the filter globals' plain ISO
            // `timestamp` against a HogDateTime object. Before the fix in
            // common/hogvm/typescript/src/utils.ts, that comparison was always false and the trigger
            // silently never fired for any live event.
            const timestampAfterJan2024 = [
                '_H',
                1,
                32,
                '2024-01-01',
                2,
                'toDateTime',
                1,
                32,
                'timestamp',
                1,
                1,
                13, // GT
            ]

            test.each([
                ['2025-01-01T00:00:00.000Z', true],
                ['2023-01-01T00:00:00.000Z', false],
            ])('event timestamp %s matches: %s', async (timestamp, expectedMatch) => {
                mockHogFunction.filters = {
                    filter_test_accounts: false,
                    bytecode: timestampAfterJan2024,
                }
                mockFilterGlobals.timestamp = timestamp

                const result = await filterFunctionInstrumented({
                    caller: 'build_hog_function_invocations',
                    fn: mockHogFunction,
                    filters: mockHogFunction.filters,
                    filterGlobals: mockFilterGlobals,
                })

                expect(result.match).toBe(expectedMatch)
            })
        })
    })

    describe('Rust shadow', () => {
        const shadowOutcomes = async (): Promise<Record<string, number>> => {
            const metric = await register.getSingleMetric('cdp_hog_filter_rust_shadow_total')?.get()
            const outcomes: Record<string, number> = {}
            for (const { labels, value } of metric?.values ?? []) {
                const key = `${labels.outcome}/${labels.error_class}`
                outcomes[key] = (outcomes[key] ?? 0) + value
            }
            return outcomes
        }

        const divergences = async (): Promise<Record<string, number>> => {
            const metric = await register.getSingleMetric('cdp_hog_filter_rust_shadow_divergence_total')?.get()
            const counts: Record<string, number> = {}
            for (const { labels, value } of metric?.values ?? []) {
                counts[String(labels.at)] = (counts[String(labels.at)] ?? 0) + value
            }
            return counts
        }

        const outcomesSince = (before: Record<string, number>, after: Record<string, number>) =>
            Object.fromEntries(
                Object.entries(after)
                    .map(([key, value]) => [key, value - (before[key] ?? 0)])
                    .filter(([, delta]) => delta !== 0)
            )

        const events: Record<string, HogFunctionFilterGlobals> = {
            pageview: convertToHogFunctionFilterGlobal(
                createHogExecutionGlobals({
                    event: {
                        uuid: 'uuid',
                        event: '$pageview',
                        elements_chain: '',
                        distinct_id: 'distinct_id',
                        url: 'http://localhost:8000/events/1',
                        properties: { $current_url: 'https://example.com/docs', $browser: 'Chrome' },
                        timestamp: '2025-01-01T00:00:00.000Z',
                    },
                })
            ),
            autocapture: convertToHogFunctionFilterGlobal(
                createHogExecutionGlobals({
                    event: {
                        uuid: 'uuid',
                        event: '$autocapture',
                        elements_chain:
                            'a.btn:href="/docs"nth-child="1"text="Read the docs"attr_id="cta";div:attr_id="root"',
                        distinct_id: 'distinct_id',
                        url: 'http://localhost:8000/events/1',
                        properties: {},
                        timestamp: '2025-01-01T00:00:00.000Z',
                    },
                    person: {
                        id: 'uuid',
                        name: 'test',
                        url: 'http://localhost:8000/persons/1',
                        properties: { email: 'someone@example.com' },
                    },
                })
            ),
            custom: convertToHogFunctionFilterGlobal(
                createHogExecutionGlobals({
                    event: {
                        uuid: 'uuid',
                        event: 'signed_up',
                        elements_chain: '',
                        distinct_id: 'distinct_id',
                        url: 'http://localhost:8000/events/1',
                        properties: { payload: '{"not json' },
                        timestamp: '2025-01-01T00:00:00.000Z',
                    },
                })
            ),
        }

        // filters_never_finish runs into the 5 second timeout on both VMs; the Rust deadline has its own test.
        const corpus = Object.entries(HOG_FILTERS_EXAMPLES).filter(
            ([name, { filters }]) => Array.isArray(filters?.bytecode) && name !== 'filters_never_finish'
        )

        const legacyHeader = new Set([
            'no_filters',
            'no_filters_data_warehouse_table',
            'pageview_or_autocapture_filter',
        ])
        const failsOnNode = (name: string, eventName: string): boolean =>
            name.startsWith('broken_filters') ||
            (eventName === 'custom' && ['filters_bad_event_json', 'filters_bad_regex'].includes(name))
        const expectedOutcome = (name: string, eventName: string): unknown => {
            if (legacyHeader.has(name)) {
                return 'rust_unsupported/legacy'
            }
            if (name === 'filters_bad_event_json' && eventName !== 'custom') {
                // jsonParse(null) is null on the Node VM and an error on the Rust VM.
                return 'rust_error/data'
            }
            return failsOnNode(name, eventName) ? 'excluded/node_error' : 'agree/none'
        }
        const divergesOn = (outcome: unknown): boolean =>
            outcome === 'rust_unsupported/legacy' || outcome === 'rust_error/data'

        let sampleRate: number
        let eventBudgetMs: number
        beforeEach(() => {
            sampleRate = defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_SAMPLE_RATE
            eventBudgetMs = defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_EVENT_BUDGET_MS
            defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_SAMPLE_RATE = 1
            defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_EVENT_BUDGET_MS = DEFAULT_TIMEOUT_MS
        })
        afterEach(() => {
            defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_SAMPLE_RATE = sampleRate
            defaultConfig.CDP_HOG_FILTER_RUST_SHADOW_EVENT_BUDGET_MS = eventBudgetMs
        })

        const readSlowly = (ms: number, thenFail = false): object => ({
            ...events.pageview,
            get slow() {
                const until = performance.now() + ms
                while (performance.now() < until) {
                    continue
                }
                if (thenFail) {
                    throw new Error('unreadable')
                }
                return 1
            },
        })

        it.each<[string, object, number, RegExp]>([
            [
                'a budget too small for any filter',
                events.pageview,
                0.000001,
                /^Event budget of 0\.000001 ms (exceeded|spent)$/,
            ],
            [
                'globals that spend the budget while Rust converts them',
                readSlowly(5),
                1,
                /^Event budget of 1 ms spent$/,
            ],
            [
                'globals that fail to convert after they spent the budget',
                readSlowly(5, true),
                1,
                /^Event budget of 1 ms spent$/,
            ],
        ])('passes the event budget to the Rust binding with %s', (_case, globals, budgetMs, expected) => {
            const addon = requireHogvmNodeModule()!
            const handle = addon.registerProgram!(['_H', 1, 29, 38])
            try {
                const [result] = addon.executeFilters!([handle], globals, { budgetMs })

                expect(result.error).toMatch(expected)
            } finally {
                addon.releaseProgram!(handle)
            }
        })

        it('returns an error for a BigInt in the globals instead of aborting the process', () => {
            const addon = requireHogvmNodeModule()!
            const handle = addon.registerProgram!(['_H', 1, 29, 38])
            try {
                const returned: unknown = addon.executeFilters!([handle], { ...events.pageview, id: 1n }, {})

                expect(String(returned)).toMatch(/^Error: rust panic: /)
            } finally {
                addon.releaseProgram!(handle)
            }
        })

        it.each<[string, unknown[], Record<string, unknown>, string]>([
            [
                'Rust fails on jsonParse after the filter read an email',
                [
                    ...['_H', 1, 32, 'email', 32, 'properties', 1, 2, 32, 'missing', 32, 'properties', 1, 2],
                    ...[2, 'jsonParse', 1, 2, 'concat', 2, 38],
                ],
                { email: 'someone@example.com' },
                'jsonParse',
            ],
            [
                'both VMs finish on different branches after toInt',
                ['_H', 1, 32, 'version', 32, 'properties', 1, 2, 2, 'toInt', 1, 40, 2, 29, 38, 30, 38],
                { version: '12px', email: 'someone@example.com' },
                'toInt',
            ],
        ])('logs where the VMs part when %s, without the email', async (_case, bytecode, properties, at) => {
            const warnings: unknown[][] = []
            jest.spyOn(logger, 'warn').mockImplementation((...args) => void warnings.push(args))

            try {
                await filterFunctionInstrumented({
                    caller: 'build_hog_function_invocations',
                    fn: {
                        id: `real-mismatch-${at}`,
                        team_id: 1,
                        name: 'Test Function',
                        type: 'destination',
                    } as HogFunctionType,
                    filters: { bytecode, filter_test_accounts: true },
                    filterGlobals: { ...events.pageview, uuid: `real-mismatch-${at}`, properties },
                })
            } finally {
                jest.restoreAllMocks()
            }

            const logged = warnings.find(
                ([, message]) => message === 'Rust HogVM filter result differs from the Node VM'
            )
            expect(logged?.[2]).toMatchObject({ divergence: { at } })
            expect(JSON.stringify(warnings)).not.toContain('someone@example.com')
        })

        describe.each(Object.keys(events))('on a %s event', (eventName) => {
            it.each(corpus)('counts how the Rust VM compares on %s', async (name, { filters }) => {
                const before = await shadowOutcomes()
                const divergedBefore = await divergences()

                const result = await filterFunctionInstrumented({
                    caller: 'build_hog_function_invocations',
                    fn: {
                        id: `${name}-${eventName}`,
                        team_id: 1,
                        name: 'Test Function',
                        type: 'destination',
                    } as HogFunctionType,
                    // filter_test_accounts makes the VM run: without it the bytecode-only and event-name shortcuts skip it.
                    filters: {
                        bytecode: filters!.bytecode,
                        bytecode_contract: filters!.bytecode_contract,
                        filter_test_accounts: true,
                    },
                    filterGlobals: { ...events[eventName] },
                })

                const outcomes = outcomesSince(before, await shadowOutcomes())
                expect(Object.values(outcomes)).toEqual([1])
                expect(result.error !== undefined).toBe(failsOnNode(name, eventName))
                const outcome = expectedOutcome(name, eventName)
                expect(Object.keys(outcomes)).toEqual([outcome])
                const diverged = outcomesSince(divergedBefore, await divergences())
                expect(Object.values(diverged)).toEqual(divergesOn(outcome) ? [1] : [])
                expect(diverged.program_load).toBe(outcome === 'rust_unsupported/legacy' ? 1 : undefined)
            })
        })
    })
})
