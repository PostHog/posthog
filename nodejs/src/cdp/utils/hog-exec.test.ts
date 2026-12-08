import { register } from 'prom-client'

import { newHogCallable, newHogClosure } from '@posthog/hogvm'

import { configureEventLoopYield, getEventLoopYieldThresholdMs } from '~/common/utils/event-loop-yield'
import { logger } from '~/common/utils/logger'

import { compileHog } from '../templates/compiler'
import { execHog, resumeHog } from './hog-exec'

async function rejectedCount(reason: string, source: string): Promise<number> {
    const metric = await register.getSingleMetric('hog_vm_rejected_input_total')?.get()
    return metric?.values.find((v) => v.labels.reason === reason && v.labels.source === source)?.value ?? 0
}

describe('hog-exec', () => {
    it('runs a bytecode array but refuses a VM state', async () => {
        // print('ran')
        const bytecode = ['_H', 1, 32, 'ran', 2, 'print', 1, 35]
        const print = jest.fn()
        const vmState = {
            bytecodes: { root: { bytecode } },
            stack: [],
            upvalues: [],
            callStack: [],
            throwStack: [],
            declaredFunctions: {},
            ops: 0,
            asyncSteps: 0,
            syncDuration: 0,
            maxMemUsed: 0,
        }

        const before = await rejectedCount('bytecode_vm_state', 'hog_function')
        const refused = await execHog(vmState, { functions: { print } }, { source: 'hog_function' })
        // Function logs print the whole error, so its name must not change.
        expect(String(refused.error)).toBe('Error: Invalid Hog bytecode: expected an array')
        expect(print).not.toHaveBeenCalled()
        expect(await rejectedCount('bytecode_vm_state', 'hog_function')).toBe(before + 1)

        const ran = await execHog(bytecode, { functions: { print } }, { source: 'hog_function' })
        expect(ran.error).toBeUndefined()
        expect(print).toHaveBeenCalledWith('ran')
    })

    it('counts bytecode without a header and does not run it', async () => {
        const print = jest.fn()
        const before = await rejectedCount('bytecode_bad_header', 'hog_flow_filter')

        const refused = await execHog(
            [32, 'ran', 2, 'print', 1, 35],
            { functions: { print } },
            { source: 'hog_flow_filter' }
        )

        expect(String(refused.error)).toBe("HogVMException: Invalid HogQL bytecode, must start with '_H'")
        expect(print).not.toHaveBeenCalled()
        expect(await rejectedCount('bytecode_bad_header', 'hog_flow_filter')).toBe(before + 1)
    })

    it('counts every refusal of a bad config but warns about it once', async () => {
        const warn = jest.spyOn(logger, 'warn')
        const context = { source: 'filter' as const, teamId: 1, functionId: 'fn-repeat' }
        const before = await rejectedCount('bytecode_not_array', 'filter')

        for (let i = 0; i < 3; i++) {
            await execHog('not-a-program', undefined, context)
        }

        expect(await rejectedCount('bytecode_not_array', 'filter')).toBe(before + 3)
        expect(warn.mock.calls.filter(([, message]) => message === 'Hog VM refused input')).toHaveLength(1)
        warn.mockRestore()
    })

    it.each([
        ['invalid_call_frame', { callStack: [{ ip: -1, chunk: 'root', stackStart: 0, argCount: 0 }] }],
        ['invalid_upvalue', { upvalues: [{ id: 0, location: 0 }] }],
        ['invalid_vm_state', { bytecodes: {} }],
        ['invalid_vm_state', { bytecode: 'not an array' }],
        ['bytecode_bad_header', { bytecodes: { root: { bytecode: ['_X', 1] } } }],
        [
            'invalid_upvalue_location',
            {
                // return the captured upvalue
                bytecodes: { root: { bytecode: ['_H', 1, 55, 0, 38] } },
                upvalues: [{ __hogUpValue__: true, id: 0, location: 99, closed: false, value: null }],
                callStack: [
                    {
                        ip: 2,
                        chunk: 'root',
                        stackStart: 0,
                        argCount: 0,
                        closure: newHogClosure(
                            newHogCallable('local', { name: '', chunk: 'root', argCount: 0, upvalueCount: 1, ip: 2 }),
                            [0]
                        ),
                    },
                ],
            },
        ],
    ])('counts a resume state refused as %s and does not run it', async (reason, override) => {
        // print('ran')
        const bytecode = ['_H', 1, 32, 'ran', 2, 'print', 1, 35]
        const print = jest.fn()
        const vmState = {
            bytecodes: { root: { bytecode } },
            stack: [],
            upvalues: [],
            callStack: [{ ip: 1, chunk: 'root', stackStart: 0, argCount: 0 }],
            throwStack: [],
            declaredFunctions: {},
            ops: 0,
            asyncSteps: 0,
            syncDuration: 0,
            maxMemUsed: 0,
            ...override,
        }

        const before = await rejectedCount(reason, 'hog_function')
        const result = await resumeHog(vmState as any, { functions: { print } }, { source: 'hog_function' })
        expect(result.error ?? result.execResult?.error).toBeDefined()
        expect(print).not.toHaveBeenCalled()
        expect(await rejectedCount(reason, 'hog_function')).toBe(before + 1)
    })

    describe('thread relief', () => {
        jest.setTimeout(10000)
        let interval: NodeJS.Timeout
        let timerTicks = 0
        const blockTime = 100
        let originalThresholdMs: number

        beforeEach(() => {
            jest.spyOn(Date, 'now').mockRestore()
            jest.useRealTimers()

            originalThresholdMs = getEventLoopYieldThresholdMs()
            configureEventLoopYield(blockTime)

            interval = setInterval(() => {
                timerTicks++
            }, 0)
        })

        afterEach(() => {
            clearInterval(interval)
            configureEventLoopYield(originalThresholdMs)
        })

        it('should process batches in a way that does not block the main thread', async () => {
            const evilFunctionCode = await compileHog(`
                fn fibonacci(number) {
                    print('I AM FIBONACCI. ')
                    if (number < 2) {
                        return number;
                    } else {
                        return fibonacci(number - 1) + fibonacci(number - 2);
                    }
                }
                print(f'fib {fibonacci(64)}');
            `)

            const numberToTest = 10
            const timerTicksAtStart: number[] = []

            const results = await Promise.all(
                Array.from({ length: numberToTest }, (_, index) =>
                    execHog(
                        evilFunctionCode,
                        {
                            timeout: blockTime,
                            functions: {
                                print: () => {
                                    timerTicksAtStart[index] ??= timerTicks
                                },
                            },
                        },
                        { source: 'hog_function' }
                    )
                )
            )

            const timings = results.map((r) => r.durationMs)
            const total = timings.reduce((x, y) => x + y, 0)

            // Timings is semi random so we can't test for exact values
            expect(total).toBeGreaterThan(100 * numberToTest)
            expect(total).toBeLessThan(200 * numberToTest) // the hog exec limiter isn't exact
            // A timer callback runs between every two executions. Without yielding, all executions
            // run in one macrotask and see the same tick count.
            expect(new Set(timerTicksAtStart).size).toBe(numberToTest)
        })
    })
})
