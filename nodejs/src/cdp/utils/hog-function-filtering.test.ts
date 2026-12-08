import { register } from 'prom-client'

import { logger } from '~/common/utils/logger'

import { ClickHouseTimestamp, ProjectId, RawClickHouseEvent } from '../../types'
import { HogFunctionFilterGlobals, HogFunctionInvocationGlobals, HogFunctionType } from '../types'
import { currentRuntimeContractHash } from './filter-runtime'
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
            // Refused before the VM runs, but still the VM's contract error, so it is not dead-lettered as ours.
            ['vm_error', { bytecode: ['_X'], filter_test_accounts: true }, 'legacy'],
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

        it('warns about a filter failing like no compiled filter would once per function, not once per event', async () => {
            const warn = jest.spyOn(logger, 'warn')
            const run = (id: string) =>
                filterFunctionInstrumented({
                    caller: 'build_hog_function_invocations',
                    fn: { id, team_id: 1, name: 'Test Function', type: 'destination' } as unknown as HogFunctionType,
                    filters: {
                        bytecode: ['_H', 1, 999],
                        bytecode_contract: currentRuntimeContractHash(),
                        filter_test_accounts: true,
                    } as HogFunctionType['filters'],
                    filterGlobals: { event: '$pageview' } as HogFunctionFilterGlobals,
                })
            try {
                for (let i = 0; i < 5; i++) {
                    expect((await run('warn-once-a')).errorClass).toBe('bug')
                }
                await run('warn-once-b')
                const warned = warn.mock.calls
                    .filter(([, message]) => String(message).includes('Filter failed in a way compiled filters do not'))
                    .map(([, , meta]) => (meta as { functionId: string }).functionId)
                expect(warned).toEqual(['warn-once-a', 'warn-once-b'])
            } finally {
                warn.mockRestore()
            }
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
})
