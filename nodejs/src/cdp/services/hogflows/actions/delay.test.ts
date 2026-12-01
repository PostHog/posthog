import { DateTime } from 'luxon'

import { FixtureHogFlowBuilder } from '~/cdp/_tests/builders/hogflow.builder'
import { createExampleHogFlowInvocation } from '~/cdp/_tests/fixtures-hogflows'

import { findActionByType } from '../hogflow-utils'
import { ActionHandlerResult } from './action.interface'
import {
    DelayHandler,
    MAX_DELAY_VALUE_FOR_DURATION_UNIT,
    MAX_WAIT_VALUE_FOR_DURATION_UNIT,
    calculatedScheduledAt,
} from './delay'

describe('calculatedScheduledAt', () => {
    let startedAtTimestamp: number

    beforeEach(() => {
        const fixedTime = new Date('2025-01-01T00:00:00.000Z')
        jest.spyOn(Date, 'now').mockReturnValue(fixedTime.getTime())
        startedAtTimestamp = DateTime.utc().toMillis()
    })

    describe('delay duration parsing', () => {
        it.each([
            ['1d', { days: 1 }],
            ['2h', { hours: 2 }],
            ['30m', { minutes: 30 }],
            ['45s', { seconds: 45 }],
            ['1.5h', { hours: 1.5 }],
        ])('should parse duration %s correctly', (duration, expected) => {
            const result = calculatedScheduledAt(duration, startedAtTimestamp)
            expect(result).toEqual(DateTime.utc().plus(expected))
        })

        it('should throw error for invalid duration format', () => {
            expect(() => calculatedScheduledAt('invalid', startedAtTimestamp)).toThrow('Invalid duration: invalid')
        })

        it('should throw error for invalid duration unit', () => {
            expect(() => calculatedScheduledAt('10x', startedAtTimestamp)).toThrow('Invalid duration: 10x')
        })
    })

    describe('delay timing', () => {
        it.each([
            ['1m', DateTime.fromISO('2025-01-01T00:00:00.000Z').toUTC().plus({ minutes: 1 })],
            ['2h', DateTime.fromISO('2025-01-01T00:00:00.000Z').toUTC().plus({ hours: 2 })],
            ['1d', DateTime.fromISO('2025-01-01T00:00:00.000Z').toUTC().plus({ days: 1 })],
        ])('should schedule for correct time with duration %s', (duration, expectedTime) => {
            const result = calculatedScheduledAt(duration, startedAtTimestamp)
            expect(result).toEqual(expectedTime)
        })

        it('should return null if delay time has already passed', () => {
            const hourAgoTimestamp = DateTime.utc().minus({ hours: 1 }).toMillis()
            const result = calculatedScheduledAt('30m', hourAgoTimestamp)
            expect(result).toBeNull()

            const halfHourAgoTimestamp = DateTime.utc().minus({ minutes: 30 }).toMillis()
            const result2 = calculatedScheduledAt('31m', halfHourAgoTimestamp)
            expect(result2).toEqual(DateTime.utc().plus({ minutes: 1 }))
        })
    })

    describe('max delay duration', () => {
        it('should use max delay duration if provided and smaller than wait time', () => {
            const result = calculatedScheduledAt('2h', startedAtTimestamp, 300)
            expect(result).toEqual(DateTime.utc().plus({ seconds: 300 }))
        })

        it('should use wait time if smaller than max delay duration', () => {
            const result = calculatedScheduledAt('1m', startedAtTimestamp, 300)
            expect(result).toEqual(DateTime.utc().plus({ minutes: 1 }))
        })

        it.each([
            ['61s', MAX_WAIT_VALUE_FOR_DURATION_UNIT, { seconds: 60 }],
            ['61m', MAX_WAIT_VALUE_FOR_DURATION_UNIT, { minutes: 60 }],
            ['25h', MAX_WAIT_VALUE_FOR_DURATION_UNIT, { hours: 24 }],
            ['31d', MAX_WAIT_VALUE_FOR_DURATION_UNIT, { days: 30 }],
            ['42d', MAX_DELAY_VALUE_FOR_DURATION_UNIT, { days: 42 }],
            ['400d', MAX_DELAY_VALUE_FOR_DURATION_UNIT, { days: 365 }],
            ['25h', MAX_DELAY_VALUE_FOR_DURATION_UNIT, { hours: 24 }],
        ])('should hold %s to the ceiling of its unit', (duration, ceilings, expected) => {
            const result = calculatedScheduledAt(duration, startedAtTimestamp, undefined, ceilings)
            expect(result).toEqual(DateTime.fromISO('2025-01-01T00:00:00.000Z').toUTC().plus(expected))
        })
    })

    describe('error handling', () => {
        it('should throw error if startedAtTimestamp is undefined', () => {
            expect(() => calculatedScheduledAt('1h', undefined)).toThrow(
                "'startedAtTimestamp' is not set or is invalid"
            )
        })

        it('should throw error if startedAtTimestamp is invalid', () => {
            expect(() => calculatedScheduledAt('1h', 0)).toThrow("'startedAtTimestamp' is not set or is invalid")
        })
    })
})

describe('DelayHandler with delay_until', () => {
    const EXPIRY_BYTECODE = ['_H', 1, 32, 'trial_expiration_at', 32, 'properties', 32, 'person', 1, 3]
    const NOW = '2025-01-01T00:00:00.000Z'

    const buildDelay = (
        config: Record<string, any>,
        personProperties: Record<string, any> = {}
    ): { invocation: ReturnType<typeof createExampleHogFlowInvocation>; action: any } => {
        const hogFlow = new FixtureHogFlowBuilder()
            .withWorkflow({
                actions: {
                    delay: { type: 'delay', config: config as any },
                    exit: { type: 'exit', config: {} },
                },
                edges: [{ from: 'delay', to: 'exit', type: 'continue' }],
            })
            .build()
        const action = findActionByType(hogFlow, 'delay')!
        const invocation = createExampleHogFlowInvocation(hogFlow, {}, { properties: personProperties })
        invocation.state.currentAction = {
            id: action.id,
            startedAtTimestamp: DateTime.fromISO(NOW).toMillis(),
        }
        return { invocation, action }
    }

    const runDelay = async (
        config: Record<string, any>,
        personProperties: Record<string, any> = {}
    ): Promise<ActionHandlerResult> => {
        const { invocation, action } = buildDelay(config, personProperties)
        return await new DelayHandler().execute({ invocation, action, result: {} as any })
    }

    const delayUntil = (overrides: Record<string, any> = {}): Record<string, any> => ({
        delay_until: {
            expression: 'person.properties.trial_expiration_at',
            bytecode: EXPIRY_BYTECODE,
            ...overrides,
        },
    })

    beforeEach(() => {
        jest.useFakeTimers()
        jest.setSystemTime(new Date(NOW))
    })

    afterEach(() => {
        jest.useRealTimers()
    })

    it.each([
        ['ISO string', '2025-01-08T00:00:00.000Z'],
        ['ISO string with no offset, read as UTC', '2025-01-08T00:00:00'],
        ['unix seconds', DateTime.fromISO('2025-01-08T00:00:00.000Z').toSeconds()],
        [
            'HogDateTime',
            { __hogDateTime__: true, dt: DateTime.fromISO('2025-01-08T00:00:00.000Z').toSeconds(), zone: 'UTC' },
        ],
    ])('parks until a date given as %s', async (_label, value) => {
        const result = await runDelay(delayUntil(), { trial_expiration_at: value })

        expect(result.scheduledAt?.toISO()).toBe(DateTime.fromISO('2025-01-08T00:00:00.000Z').toUTC().toISO())
        expect(result.nextAction).toBeUndefined()
    })

    it.each([
        ['a day before', '-1d', '2025-01-07T00:00:00.000Z'],
        ['three days before', '-3d', '2025-01-05T00:00:00.000Z'],
        ['two hours after', '2h', '2025-01-08T02:00:00.000Z'],
    ])('applies an offset of %s', async (_label, offset, expected) => {
        const result = await runDelay(delayUntil({ offset }), { trial_expiration_at: '2025-01-08T00:00:00.000Z' })

        expect(result.scheduledAt?.toISO()).toBe(DateTime.fromISO(expected).toUTC().toISO())
    })

    it('continues immediately when the date has already passed', async () => {
        const result = await runDelay(delayUntil(), { trial_expiration_at: '2024-12-01T00:00:00.000Z' })

        expect(result.scheduledAt).toBeUndefined()
        expect(result.nextAction?.type).toBe('exit')
    })

    it('continues when the offset pulls the date into the past', async () => {
        const result = await runDelay(delayUntil({ offset: '-3d' }), {
            trial_expiration_at: '2025-01-02T00:00:00.000Z',
        })

        expect(result.nextAction?.type).toBe('exit')
    })

    it('keeps an offset larger than a fixed delay allows', async () => {
        const result = await runDelay(delayUntil({ offset: '-48h' }), {
            trial_expiration_at: '2025-01-05T00:00:00.000Z',
        })

        expect(result.scheduledAt?.toUTC().toISO()).toBe(DateTime.fromISO('2025-01-03T00:00:00.000Z').toUTC().toISO())
    })

    it('falls back to the default maximum when the configured one is unreadable', async () => {
        const result = await runDelay(
            { ...delayUntil(), max_delay_duration: 'whenever' },
            { trial_expiration_at: '2025-01-08T00:00:00.000Z' }
        )

        expect(result.scheduledAt?.toUTC().toISO()).toBe(DateTime.fromISO('2025-01-08T00:00:00.000Z').toUTC().toISO())
        expect(result.nextAction).toBeUndefined()
    })

    it('clamps a far-future date to the default maximum', async () => {
        const result = await runDelay(delayUntil(), { trial_expiration_at: '2030-01-01T00:00:00.000Z' })

        expect(result.scheduledAt?.toISO()).toBe(DateTime.fromISO(NOW).toUTC().plus({ days: 30 }).toISO())
    })

    it('clamps an offset too large to represent to the default maximum', async () => {
        const result = await runDelay(delayUntil({ offset: '100000000000000000000d' }), {
            trial_expiration_at: '2025-01-08T00:00:00.000Z',
        })

        expect(result.scheduledAt?.toISO()).toBe(DateTime.fromISO(NOW).toUTC().plus({ days: 30 }).toISO())
        expect(result.nextAction).toBeUndefined()
    })

    it.each([
        ['2d', { days: 2 }],
        ['90d', { days: 90 }],
        ['400d', { days: 365 }],
    ])('honours a configured maximum of %s', async (maxDelayDuration, expected) => {
        const result = await runDelay(
            { ...delayUntil(), max_delay_duration: maxDelayDuration },
            { trial_expiration_at: '2027-01-01T00:00:00.000Z' }
        )

        expect(result.scheduledAt?.toISO()).toBe(DateTime.fromISO(NOW).toUTC().plus(expected).toISO())
    })

    it.each([
        ['the property is missing', {}],
        ['the property is not a date', { trial_expiration_at: 'whenever' }],
        ['the property is a unix millisecond timestamp', { trial_expiration_at: 1798761600000 }],
    ])('fails when %s', async (_label, personProperties) => {
        await expect(runDelay(delayUntil(), personProperties)).rejects.toThrow(
            'The date to wait for did not evaluate to a date'
        )
    })

    it('fails when the expression was never compiled', async () => {
        await expect(
            runDelay({ delay_until: { expression: 'person.properties.x', bytecode_error: 'boom' } })
        ).rejects.toThrow('Could not read the date to wait for: boom')
    })

    it('falls back to the saved instant when the expression errors on a resume', async () => {
        const { invocation, action } = buildDelay(delayUntil())
        invocation.state.currentAction!.delayUntilAt = '2025-01-08T00:00:00.000Z'
        delete (invocation.filterGlobals as any).person

        const result = await new DelayHandler().execute({ invocation, action, result: {} as any })

        expect(result.scheduledAt?.toISO()).toBe(DateTime.fromISO('2025-01-08T00:00:00.000Z').toUTC().toISO())
        expect(invocation.state.currentAction!.delayUntilUnresolved).toBeUndefined()
    })

    it('marks the wait unresolved when the expression errors and no instant was saved', async () => {
        const { invocation, action } = buildDelay(delayUntil())
        delete (invocation.filterGlobals as any).person

        await expect(new DelayHandler().execute({ invocation, action, result: {} as any })).rejects.toThrow(
            'Could not read the date to wait for'
        )
        expect(invocation.state.currentAction!.delayUntilUnresolved).toBe(true)
    })

    it.each([
        ['UTC by default', {}, '2025-01-08T00:00:00.000Z'],
        ['a configured zone', { timezone: 'Asia/Tokyo' }, '2025-01-07T15:00:00.000Z'],
        ['a zone behind UTC', { timezone: 'America/New_York' }, '2025-01-08T05:00:00.000Z'],
    ])('reads a date with no offset of its own in %s', async (_label, zoneConfig, expected) => {
        const result = await runDelay(delayUntil(zoneConfig), { trial_expiration_at: '2025-01-08' })

        expect(result.scheduledAt?.toUTC().toISO()).toBe(DateTime.fromISO(expected).toUTC().toISO())
    })

    it.each([
        ['an offset-bearing string', '2025-01-08T00:00:00+00:00'],
        ['unix seconds', DateTime.fromISO('2025-01-08T00:00:00.000Z').toSeconds()],
    ])('leaves %s alone whatever the zone says', async (_label, value) => {
        const result = await runDelay(delayUntil({ timezone: 'Asia/Tokyo' }), { trial_expiration_at: value })

        expect(result.scheduledAt?.toUTC().toISO()).toBe(DateTime.fromISO('2025-01-08T00:00:00.000Z').toUTC().toISO())
    })

    it("reads the date in the person's own timezone", async () => {
        const result = await runDelay(delayUntil({ use_person_timezone: true, fallback_timezone: 'Europe/Berlin' }), {
            trial_expiration_at: '2025-01-08',
            $geoip_time_zone: 'Asia/Tokyo',
        })

        expect(result.scheduledAt?.toUTC().toISO()).toBe(DateTime.fromISO('2025-01-07T15:00:00.000Z').toUTC().toISO())
    })

    it("follows the person's timezone when it changes while the run is parked", async () => {
        const { invocation, action } = buildDelay(delayUntil({ use_person_timezone: true, fallback_timezone: 'UTC' }), {
            trial_expiration_at: '2025-01-08',
            $geoip_time_zone: 'Asia/Tokyo',
        })

        const parked = await new DelayHandler().execute({ invocation, action, result: {} as any })
        expect(parked.scheduledAt?.toUTC().toISO()).toBe(DateTime.fromISO('2025-01-07T15:00:00.000Z').toUTC().toISO())

        invocation.person!.properties.$geoip_time_zone = 'America/New_York'
        const onWake = await new DelayHandler().execute({ invocation, action, result: {} as any })

        expect(onWake.scheduledAt?.toUTC().toISO()).toBe(DateTime.fromISO('2025-01-08T05:00:00.000Z').toUTC().toISO())
    })

    it('reads a local time inside a repeated hour as the first of the two', async () => {
        const dayBefore = '2025-10-25T00:00:00.000Z'
        jest.setSystemTime(new Date(dayBefore))
        const { invocation, action } = buildDelay(delayUntil({ timezone: 'Europe/Berlin' }), {
            trial_expiration_at: '2025-10-26T02:30:00',
        })
        invocation.state.currentAction!.startedAtTimestamp = DateTime.fromISO(dayBefore).toMillis()

        const result = await new DelayHandler().execute({ invocation, action, result: {} as any })

        expect(result.scheduledAt?.toUTC().toISO()).toBe(DateTime.fromISO('2025-10-26T00:30:00.000Z').toUTC().toISO())
    })

    it('falls back when the person has no timezone', async () => {
        const result = await runDelay(delayUntil({ use_person_timezone: true, fallback_timezone: 'Europe/Berlin' }), {
            trial_expiration_at: '2025-01-08',
        })

        expect(result.scheduledAt?.toUTC().toISO()).toBe(DateTime.fromISO('2025-01-07T23:00:00.000Z').toUTC().toISO())
    })

    it('clears the unresolved marker once the wait resolves', async () => {
        const { invocation, action } = buildDelay(delayUntil(), { trial_expiration_at: '2025-01-08T00:00:00.000Z' })
        invocation.state.currentAction!.delayUntilUnresolved = true

        await new DelayHandler().execute({ invocation, action, result: {} as any })

        expect(invocation.state.currentAction!.delayUntilUnresolved).toBeUndefined()
    })

    it.each([
        ['NaN', NaN],
        ['Infinity', Infinity],
    ])('fails on a HogDateTime holding %s', async (_label, seconds) => {
        await expect(
            runDelay(delayUntil(), { trial_expiration_at: { __hogDateTime__: true, dt: seconds, zone: 'UTC' } })
        ).rejects.toThrow('The date to wait for did not evaluate to a date')
    })

    it('still delays by a fixed duration when that is what is configured', async () => {
        const result = await runDelay({ delay_duration: '2h' })

        expect(result.scheduledAt?.toISO()).toBe(DateTime.fromISO(NOW).toUTC().plus({ hours: 2 }).toISO())
    })
})
