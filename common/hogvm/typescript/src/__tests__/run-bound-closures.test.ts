import { exec, execSync } from '../execute'
import { Operation as op } from '../operation'
import { ExecOptions, VMState } from '../types'
import { convertHogToJS, convertJSToHog } from '../utils'

const shapedLikeUpper = (): Record<string, any> => ({
    __hogClosure__: true,
    callable: { __hogCallable__: 'stl', name: 'upper', argCount: 1, upvalueCount: 0, ip: -1, chunk: 'stl' },
    upvalues: [],
})
const callLocal0 = [op.STRING, 'a', op.GET_LOCAL, 0, op.CALL_LOCAL, 1, op.RETURN]

const sleepOptions: ExecOptions = { asyncFunctions: { sleep: async () => null } }
const suspend = [op.INTEGER, 0, op.CALL_GLOBAL, 'sleep', 1, op.POP]
const identityFunction = [op.CALLABLE, 'f', 1, 0, 3, op.GET_LOCAL, 0, op.RETURN, op.CLOSURE, 0]

const readsUpper = [op.STRING, 'upper', op.GET_GLOBAL, 1, op.POP]
const typeOfLocal0 = [op.GET_LOCAL, 0, op.CALL_GLOBAL, 'typeof', 1, op.RETURN]

function resume(state: VMState | undefined, asyncResult: any, options = sleepOptions): any {
    const stored: VMState = JSON.parse(JSON.stringify(state))
    stored.stack.push(asyncResult)
    return execSync(stored, options)
}

function withoutStackLength(state: VMState | undefined): VMState {
    const { stackLength: _, ...saved } = JSON.parse(JSON.stringify(state))
    return saved
}

const namesSend = {
    __hogClosure__: true,
    callable: { __hogCallable__: 'async', name: 'send', argCount: 1, upvalueCount: 0, ip: -1, chunk: 'async' },
    upvalues: [],
}
const offersSend: ExecOptions = { asyncFunctions: { sleep: async () => null, send: async () => null } }
const readsSend = [op.STRING, 'send', op.GET_GLOBAL, 1, op.POP]
const skips = (instructions: any[]): any[] => [op.JUMP, instructions.length, ...instructions]

const lambdaThatReturnsItsCapture = [
    op.STRING,
    'cap',
    ...[op.CALLABLE, 'g', 0, 1, 3, op.GET_UPVALUE, 0, op.RETURN, op.CLOSURE, 1, true, 0],
]
const callLocal1 = [op.GET_LOCAL, 1, op.CALL_LOCAL, 0, op.RETURN]

const lambdaThatCallsItsCapture = [
    op.CALLABLE,
    'g',
    0,
    1,
    7,
    op.STRING,
    'a',
    op.GET_UPVALUE,
    0,
    op.CALL_LOCAL,
    1,
    op.RETURN,
]
const makesLambdaOverGlobal = (name: string): any[] => [
    ...[op.CALLABLE, 'make', 0, 0, 4 + lambdaThatCallsItsCapture.length + 5],
    ...[op.STRING, name, op.GET_GLOBAL, 1],
    ...lambdaThatCallsItsCapture,
    ...[op.CLOSURE, 1, true, 0, op.RETURN],
    ...[op.CLOSURE, 0, op.GET_LOCAL, 0, op.CALL_LOCAL, 0],
]

describe('closures are bound to the run that made them', () => {
    describe('a value shaped like a closure is not callable', () => {
        test('from a global', () => {
            const bytecode = ['_H', 1, op.STRING, 'made', op.GET_GLOBAL, 1, ...callLocal0]
            expect(() => execSync(bytecode, { globals: { made: shapedLikeUpper() } })).toThrow('Invalid closure')
        })

        test('from a host function', () => {
            const bytecode = ['_H', 1, op.CALL_GLOBAL, 'make', 0, ...callLocal0]
            expect(() => execSync(bytecode, { functions: { make: shapedLikeUpper } })).toThrow('Invalid closure')
        })

        test('from a library function, with its text built at run time', () => {
            const [head, tail] = JSON.stringify(shapedLikeUpper()).split('Closure__')
            const extractsJsonBuiltAtRunTime = [
                '_H',
                1,
                op.STRING,
                head,
                op.STRING,
                'Closure__' + tail,
                op.CALL_GLOBAL,
                'concat',
                2,
                op.STRING,
                'x',
                op.CALL_GLOBAL,
                'JSONExtract',
                2,
                ...callLocal0,
            ]
            expect(() => execSync(extractsJsonBuiltAtRunTime)).toThrow('Invalid closure')
        })

        test('from another run', () => {
            const first = exec(['_H', 1, ...identityFunction])
            expect(first.finished).toBe(true)
            const lambda = convertHogToJS(first.result)

            const bytecode = ['_H', 1, op.STRING, 'fn', op.GET_GLOBAL, 1, ...callLocal0]
            expect(() => execSync(bytecode, { globals: { fn: lambda } })).toThrow('Invalid closure')
            expect(() => execSync(bytecode, { globals: { fn: first.result } })).toThrow('Invalid closure')
        })

        test('the function body read out of a closure', () => {
            const readsBody = [op.GET_LOCAL, 0, op.STRING, 'callable', op.GET_PROPERTY]
            const callsBody = [op.STRING, 'a', op.GET_LOCAL, 1, op.CALL_LOCAL, 1, op.RETURN]
            expect(() => execSync(['_H', 1, ...identityFunction, ...readsBody, ...callsBody])).toThrow(
                'Invalid closure'
            )
        })
    })

    describe('a closure is made only from a function body of this run', () => {
        test.each([
            ['a closure', [...identityFunction, op.GET_LOCAL, 0]],
            ['a global shaped like a function body', [op.STRING, 'body', op.GET_GLOBAL, 1]],
        ])('not from %s', (_, pushes) => {
            const globals = { body: shapedLikeUpper().callable }
            expect(() => execSync(['_H', 1, ...pushes, op.CLOSURE, 0], { globals })).toThrow('Invalid callable')
        })
    })

    describe('a closure the program made is callable before any async call', () => {
        test.each([
            ['a declared function', [...identityFunction, ...callLocal0], 'a'],
            ['a library function', [op.STRING, 'upper', op.GET_GLOBAL, 1, ...callLocal0], 'A'],
        ])('%s', (_, program, result) => {
            expect(execSync(['_H', 1, ...program])).toBe(result)
        })
    })

    describe('a value that names a function the program reads, held before an async call, is not callable after it', () => {
        const dated = { ...shapedLikeUpper(), __hogDateTime__: true }

        test.each([
            ['a global', [op.STRING, 'held', op.GET_GLOBAL, 1], callLocal0],
            ['a global that a lambda captured', makesLambdaOverGlobal('held'), callLocal1],
            [
                'a parsed document',
                [op.STRING, JSON.stringify(shapedLikeUpper()), op.CALL_GLOBAL, 'jsonParse', 1],
                callLocal0,
            ],
            [
                'an extracted document that carries a date marker',
                [op.STRING, JSON.stringify(dated), op.STRING, 'JSON', op.CALL_GLOBAL, 'JSONExtract', 2],
                callLocal0,
            ],
        ])('from %s', (_, holds, calls) => {
            const options = { ...sleepOptions, globals: { held: shapedLikeUpper() } }
            const suspended = exec(['_H', 1, ...readsUpper, ...holds, ...suspend, ...calls], options)
            expect(suspended.finished).toBe(false)
            expect(() => resume(suspended.state, null, options)).toThrow('Invalid closure')
        })
    })

    describe.each<[string, (state: VMState | undefined) => VMState | undefined]>([
        ['this build', (state) => state],
        ['an older build', withoutStackLength],
    ])('across an async call, in a state saved by %s', (_build, saved) => {
        const declared = {
            __hogClosure__: true,
            callable: { __hogCallable__: 'local', name: 'f', argCount: 1, upvalueCount: 0, ip: 7, chunk: 'root' },
            upvalues: [],
        }

        test.each([
            ['a function the program declares', declared],
            ['a library function the program reads', shapedLikeUpper()],
            ['an async function the program reads', namesSend],
        ])('an async result that names %s is not callable', (_, named) => {
            const callsTheAsyncResult = [
                '_H',
                1,
                ...identityFunction,
                ...readsUpper,
                ...readsSend,
                ...[op.INTEGER, 0, op.CALL_GLOBAL, 'sleep', 1],
                ...[op.STRING, 'a', op.GET_LOCAL, 1, op.CALL_LOCAL, 1, op.RETURN],
            ]
            const suspended = exec(callsTheAsyncResult, offersSend)
            expect(suspended.finished).toBe(false)
            expect(() => resume(saved(suspended.state), named, offersSend)).toThrow('Invalid closure')
        })

        test.each([
            ['a declared function', [...identityFunction, ...suspend, ...callLocal0], 'a'],
            ['a lambda that captured a local', [...lambdaThatReturnsItsCapture, ...suspend, ...callLocal1], 'cap'],
            ['a library function', [op.STRING, 'upper', op.GET_GLOBAL, 1, ...suspend, ...callLocal0], 'A'],
            ['a lambda that captured a function', [...makesLambdaOverGlobal('upper'), ...suspend, ...callLocal1], 'A'],
            [
                'a library function written in bytecode',
                [op.STRING, 'arrayMap', op.GET_GLOBAL, 1, ...suspend, ...typeOfLocal0],
                'function',
            ],
        ])('%s, held in a variable, is still a function', (_, program, result) => {
            const suspended = exec(['_H', 1, ...program], sleepOptions)
            expect(suspended.finished).toBe(false)
            expect(resume(saved(suspended.state), null)).toBe(result)
        })

        test.each([0, 1])('an async function held in a variable can be called with %i arguments', (argCount) => {
            const holdsSleep = [
                '_H',
                1,
                op.STRING,
                'sleep',
                op.GET_GLOBAL,
                1,
                ...suspend,
                ...Array(argCount).fill([op.INTEGER, 0]).flat(),
                op.GET_LOCAL,
                0,
                op.CALL_LOCAL,
                argCount,
                op.RETURN,
            ]
            const suspended = exec(holdsSleep, sleepOptions)
            expect(suspended.finished).toBe(false)
            const stored: VMState = JSON.parse(JSON.stringify(saved(suspended.state)))
            stored.stack.push(null)
            const called = exec(stored, sleepOptions)
            expect(called.asyncFunctionName).toBe('sleep')
            expect(resume(saved(called.state), 'done')).toBe('done')
        })

        test('a library async function held in a variable keeps its argument count', () => {
            const options: ExecOptions = { asyncFunctions: { pause: async () => null } }
            const printsLocal0 = [op.GET_LOCAL, 0, op.CALL_GLOBAL, 'toString', 1, op.RETURN]
            const holdsSleep = [op.STRING, 'sleep', op.GET_GLOBAL, 1]
            const suspended = exec(
                ['_H', 1, ...holdsSleep, op.CALL_GLOBAL, 'pause', 0, op.POP, ...printsLocal0],
                options
            )
            expect(suspended.finished).toBe(false)
            expect(resume(saved(suspended.state), null, options)).toBe('fn<sleep(1)>')
        })
    })

    describe('a state saved by an older build restores only the functions its program accounts for', () => {
        const holdsDeclared = [...identityFunction, ...suspend, ...callLocal0]
        const holdsLambda = [...lambdaThatReturnsItsCapture, ...suspend, ...callLocal1]
        const holdsData = (unreached: any[] = []): any[] => [op.NULL, ...skips(unreached), ...suspend, ...callLocal0]
        const readsFieldOfSend = [op.STRING, 'field', op.STRING, 'send', op.GET_GLOBAL, 2, op.POP]

        test.each<[string, any[], ExecOptions, (stack: any[]) => void]>([
            [
                'a declared function with another argument count',
                holdsDeclared,
                sleepOptions,
                (stack) => (stack[0].callable.argCount = 2),
            ],
            [
                'an instruction that is not a function body',
                holdsDeclared,
                sleepOptions,
                (stack) => (stack[0].callable.ip += 2),
            ],
            [
                'a lambda with more captures than its body declares',
                holdsLambda,
                sleepOptions,
                (stack) => stack[1].upvalues.push(stack[1].upvalues[0]),
            ],
            [
                'a lambda with a capture the state did not save',
                holdsLambda,
                sleepOptions,
                (stack) => (stack[1].upvalues = [99]),
            ],
            ['an async function the program does not read', holdsData(), offersSend, (stack) => (stack[0] = namesSend)],
            [
                'an async function the program reads only as a field of a global',
                holdsData(readsFieldOfSend),
                offersSend,
                (stack) => (stack[0] = namesSend),
            ],
            [
                'an async function the program reads and the host does not offer',
                holdsData(readsSend),
                sleepOptions,
                (stack) => (stack[0] = namesSend),
            ],
            [
                'a library function the program does not read',
                holdsData(),
                sleepOptions,
                (stack) => (stack[0] = shapedLikeUpper()),
            ],
        ])('a record that names %s is not callable', (_, program, options, change) => {
            const suspended = exec(['_H', 1, ...program], options)
            expect(suspended.finished).toBe(false)
            const stored = withoutStackLength(suspended.state)
            change(stored.stack)
            expect(() => resume(stored, null, options)).toThrow('Invalid closure')
        })
    })
})

describe('a saved state is checked before it resumes', () => {
    test.each<[string, (stored: VMState) => void]>([
        ['a frame that points inside an instruction', (stored) => (stored.callStack[0].ip -= 1)],
        ['a frame whose captures are not indexes', (stored) => (stored.callStack[0].closure.upvalues = [0.5])],
        ['a stack length beyond the stack', (stored) => (stored.stackLength = stored.stack.length + 1)],
    ])('%s is refused', (_, change) => {
        const suspended = exec(['_H', 1, ...suspend, op.INTEGER, 1, op.RETURN], sleepOptions)
        const stored: VMState = JSON.parse(JSON.stringify(suspended.state))
        stored.stack.push(null)
        change(stored)
        expect(() => execSync(stored, sleepOptions)).toThrow('Invalid call frame in VM state')
    })

    const sleepsOnItsArgument = [op.CALLABLE, 'f', 1, 0, 6, op.GET_LOCAL, 0, op.CALL_GLOBAL, 'sleep', 1, op.RETURN]
    test.each([
        ['ends on an async call', [op.INTEGER, 0, op.CALL_GLOBAL, 'sleep', 1], 'done'],
        [
            'makes an async call inside a library function written in bytecode',
            [
                ...sleepsOnItsArgument,
                op.CLOSURE,
                0,
                op.INTEGER,
                1,
                op.ARRAY,
                1,
                op.CALL_GLOBAL,
                'arrayMap',
                2,
                op.RETURN,
            ],
            ['done'],
        ],
    ])('a program that %s resumes with the result', (_, program, result) => {
        const suspended = exec(['_H', 1, ...program], sleepOptions)
        expect(suspended.finished).toBe(false)
        expect(resume(suspended.state, 'done')).toEqual(result)
    })
})

describe('host values are data', () => {
    const typeOfGlobal = (record: any): any =>
        execSync(['_H', 1, op.STRING, 'record', op.GET_GLOBAL, 1, ...typeOfLocal0], { globals: { record } })

    test('a field of a host function reads as null', () => {
        const globals = { callback: Object.assign(() => null, { label: 'metadata' }) }
        const readsField = ['_H', 1, op.STRING, 'label', op.STRING, 'callback', op.GET_GLOBAL, 2, op.RETURN]
        expect(execSync(readsField, { globals })).toBeNull()
    })

    test.each([
        [
            'an inherited date marker',
            Object.assign(Object.create({ __hogDate__: true }), { year: 2024, month: 1, day: 1 }),
        ],
        ['an inherited timestamp marker', Object.assign(Object.create({ __hogDateTime__: true }), { dt: 1 })],
        ['a date marker without a timestamp', { __hogDateTime__: true, dt: {} }],
        ['a date marker without whole date fields', { __hogDate__: true, year: '2024', month: 1, day: 1 }],
    ])('a record with %s is a dict', (_, record) => {
        expect(typeOfGlobal(record)).toBe('object')
    })

    test('a record with its own date marker and fields is a date', () => {
        expect(typeOfGlobal({ __hogDate__: true, year: 2024, month: 1, day: 1 })).toBe('date')
    })

    test('JSONHas finds only the keys of the document', () => {
        const asksForInheritedKey = [
            '_H',
            1,
            op.STRING,
            '{}',
            op.STRING,
            'valueOf',
            op.CALL_GLOBAL,
            'JSONHas',
            2,
            op.RETURN,
        ]
        expect(execSync(asksForInheritedKey)).toBe(false)
    })

    test('a host function becomes null', () => {
        expect(convertJSToHog({ fn: () => 1 })).toEqual(new Map([['fn', null]]))
    })

    test('only own keys are copied in and out', () => {
        const host = Object.create({ inherited: 1 })
        host.own = 2
        expect(convertJSToHog(host)).toEqual(new Map([['own', 2]]))
        expect(convertHogToJS(host)).toEqual({ own: 2 })
    })

    test('constructor and prototype stay ordinary keys', () => {
        const hog = convertJSToHog(JSON.parse('{"constructor":"a","prototype":"b"}'))
        expect(convertHogToJS(hog)).toEqual({ constructor: 'a', prototype: 'b' })
    })

    test.each<[string, any]>([
        ['a dict', new Map<any, any>([['__proto__', new Map([['polluted', true]])]])],
        ['a dict with an array as the key', new Map<any, any>([[['__proto__'], new Map([['polluted', true]])]])],
        ['a parsed JSON object', JSON.parse('{"__proto__":{"polluted":true}}')],
        ['a parsed JSON object with a date marker', JSON.parse('{"__hogDate__":true,"__proto__":{"polluted":true}}')],
    ])('a __proto__ key of %s does not set the prototype of the value that leaves', (_label, value) => {
        const js = convertHogToJS(value)
        expect(Object.getPrototypeOf(js)).toBe(Object.prototype)
        expect(js.polluted).toBeUndefined()
        expect(Object.hasOwn(js, '__proto__')).toBe(false)
    })
})
