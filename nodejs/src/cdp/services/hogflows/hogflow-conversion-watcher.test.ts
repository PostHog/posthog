import { register } from 'prom-client'

import { HogFlow } from '~/cdp/schema/hogflow'

import { createExampleHogFlowInvocation } from '../../_tests/fixtures-hogflows'
import { CyclotronJobInvocationHogFlow } from '../../types'
import {
    DEFAULT_CONVERSION_WINDOW_MINUTES,
    MAX_CONVERSION_WINDOW_MINUTES,
    buildConversionWatcher,
} from './conversion-watcher'

describe('buildConversionWatcher', () => {
    const propertyBytecode = ['_H', 1, 32, 'Chrome', 32, '$browser', 32, 'properties', 32, 'person', 1, 3, 11]
    const eventBytecode = ['_H', 1, 32, 'signed_up', 32, 'event', 1, 1, 11]

    const propertyGoal = {
        filters: [{ key: '$browser', type: 'person', value: ['Chrome'], operator: 'exact' }],
        bytecode: propertyBytecode,
    }
    const eventGoal = {
        filters: [],
        bytecode: [],
        events: [{ filters: { events: [{ id: 'signed_up' }], bytecode: eventBytecode } }],
    }
    const noGoal = { filters: [], bytecode: [] }

    const invocationFor = (conversion: any, flowOverrides: Partial<HogFlow> = {}): CyclotronJobInvocationHogFlow => {
        const hogFlow = { id: 'flow-1', team_id: 1, version: 3, conversion, ...flowOverrides } as unknown as HogFlow
        return createExampleHogFlowInvocation(hogFlow, { flowVersion: hogFlow.version })
    }

    it.each([
        ['a property goal', propertyGoal, true],
        ['an event goal', eventGoal, true],
        ['no goal configured', noGoal, false],
    ])('builds a watcher for a workflow with %s', (_name, conversion, expected) => {
        expect(buildConversionWatcher(invocationFor(conversion)) !== null).toBe(expected)
    })

    it('carries the ids the matcher and the conversion query both need', () => {
        const invocation = invocationFor(propertyGoal)

        expect(buildConversionWatcher(invocation)).toMatchObject({
            run_id: invocation.id,
            function_id: 'flow-1',
            team_id: 1,
            distinct_id: 'distinct_id',
            flow_version: 3,
        })
    })

    it('pins the goal as it stood at enrollment', () => {
        expect(buildConversionWatcher(invocationFor(propertyGoal))?.goal).toEqual({ properties: propertyBytecode })
        expect(buildConversionWatcher(invocationFor(eventGoal))?.goal).toEqual({ events: [eventBytecode] })
    })

    it('drops an event goal that targets neither an event nor an action', () => {
        const emptyTarget = {
            filters: [],
            bytecode: [],
            events: [{ filters: { bytecode: [1] } }],
        }

        expect(buildConversionWatcher(invocationFor(emptyTarget))).toBeNull()
    })

    it('expires after the default when no window is configured', () => {
        const before = Date.now()
        const watcher = buildConversionWatcher(invocationFor(propertyGoal))

        const minutes = (watcher!.expires_at.getTime() - before) / 60_000
        expect(minutes).toBeGreaterThanOrEqual(DEFAULT_CONVERSION_WINDOW_MINUTES)
        expect(minutes).toBeLessThan(DEFAULT_CONVERSION_WINDOW_MINUTES + 1)
    })

    it('ignores a row still carrying the removed legacy field', () => {
        const before = Date.now()
        const watcher = buildConversionWatcher(
            invocationFor({ ...propertyGoal, window_minutes: 60 } as unknown as typeof propertyGoal)
        )

        const minutes = (watcher!.expires_at.getTime() - before) / 60_000
        expect(minutes).toBeGreaterThanOrEqual(DEFAULT_CONVERSION_WINDOW_MINUTES)
    })

    it.each([
        ['a duration string', { window: '7d' }, 7 * 24 * 60],
        ['hours', { window: '12h' }, 12 * 60],
        ['a duration string past the cap', { window: '400d' }, MAX_CONVERSION_WINDOW_MINUTES],
    ])('expires after %s', (_name, conversionWindow, expectedMinutes) => {
        const before = Date.now()
        const watcher = buildConversionWatcher(invocationFor({ ...propertyGoal, ...conversionWindow }))

        const minutes = (watcher!.expires_at.getTime() - before) / 60_000
        expect(minutes).toBeGreaterThanOrEqual(expectedMinutes)
        expect(minutes).toBeLessThan(expectedMinutes + 1)
    })

    it('counts a run whose window was shortened to the cap, and only then', async () => {
        const clamped = async (): Promise<number> =>
            ((await register.getSingleMetric('cdp_conversion_window_clamped')?.get())?.values[0]?.value as number) ?? 0

        const before = await clamped()

        buildConversionWatcher(invocationFor({ ...propertyGoal, window: '400d' }))
        expect(await clamped()).toBe(before + 1)

        buildConversionWatcher(invocationFor({ ...propertyGoal, window: '365d' }))
        expect(await clamped()).toBe(before + 1)
    })

    it('counts a run whose stored window string could not be parsed, and only then', async () => {
        const invalidCount = async (): Promise<number> =>
            ((await register.getSingleMetric('cdp_conversion_window_invalid')?.get())?.values[0]?.value as number) ?? 0

        const before = await invalidCount()

        const start = Date.now()
        const fallback = buildConversionWatcher(invocationFor({ ...propertyGoal, window: '٧d' }))
        const minutes = (fallback!.expires_at.getTime() - start) / 60_000
        expect(minutes).toBeGreaterThanOrEqual(DEFAULT_CONVERSION_WINDOW_MINUTES)
        expect(minutes).toBeLessThan(DEFAULT_CONVERSION_WINDOW_MINUTES + 1)
        expect(await invalidCount()).toBe(before + 1)

        buildConversionWatcher(invocationFor({ ...propertyGoal, window: '7d' }))
        expect(await invalidCount()).toBe(before + 1)
    })

    it('does not build a watcher for a run that has already started', () => {
        const invocation = invocationFor(propertyGoal)
        invocation.state.currentAction = { id: 'some_action', startedAtTimestamp: Date.now() }

        expect(buildConversionWatcher(invocation)).toBeNull()
    })
})
