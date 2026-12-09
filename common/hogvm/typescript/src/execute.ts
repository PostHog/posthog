import { ProgramSites, programSites } from './callable-sites'
import {
    CALLSTACK_LENGTH,
    DEFAULT_MAX_ASYNC_STEPS,
    DEFAULT_MAX_MEMORY,
    DEFAULT_TIMEOUT_MS,
    MAX_FUNCTION_ARGS_LENGTH,
} from './constants'
import { isHogError, isHogUpValue, newHogCallable, newHogClosure } from './objects'
import { Operation, operations } from './operation'
import { BYTECODE_STL } from './stl/bytecode'
import { ASYNC_STL, STL } from './stl/stl'
import {
    BytecodeEntry,
    Bytecodes,
    CallFrame,
    ExecOptions,
    ExecResult,
    HogCallable,
    HogClosure,
    HogUpValue,
    STLFunction,
    Telemetry,
    ThrowFrame,
    VMState,
} from './types'
import {
    calculateCost,
    convertHogToJS,
    convertJSToHog,
    getNestedValue,
    HogVMException,
    like,
    setNestedValue,
    UncaughtHogVMException,
    unifyComparisonTypes,
} from './utils'

const ORDERING_OPERATIONS = new Set([Operation.GT, Operation.GT_EQ, Operation.LT, Operation.LT_EQ])

/**
 * The standard library reports a bad argument with a plain Error, or lets the engine throw a
 * TypeError when a value of the wrong type meets a method call. Both depend on the event, so both
 * become Hog data errors. A ReferenceError can only come from the library's own code and stays
 * what it is. Checked by name, because an error from a native module or another realm fails
 * instanceof against this realm's Error.
 */
function asDataError(error: unknown): unknown {
    if (error instanceof HogVMException || typeof error !== 'object' || error === null) {
        return error
    }
    const { name, message } = error as { name?: unknown; message?: unknown }
    if (typeof message !== 'string' || name === 'ReferenceError') {
        return error
    }
    return new HogVMException(message, 'data', { cause: error })
}

function callStl(
    fn: (args: any[], name: string, options?: ExecOptions) => any,
    args: any[],
    name: string,
    options?: ExecOptions
): any {
    try {
        return fn(args, name, options)
    } catch (error) {
        throw asDataError(error)
    }
}

/** For an operator whose failure depends on the values it met, such as `in` on a non-container. */
function onValues<T>(fn: () => T): T {
    try {
        return fn()
    } catch (error) {
        throw asDataError(error)
    }
}

function compareValues(left: any, right: any, operation: Operation): boolean {
    // SQL semantics: a null on either side of an ordering comparison is no match. Without this the
    // native operator reads null as 0, so `length(missing) < 3` would match.
    if (
        ORDERING_OPERATIONS.has(operation) &&
        (left === null || left === undefined || right === null || right === undefined)
    ) {
        return false
    }
    ;[left, right] = unifyComparisonTypes(left, right)

    if (Array.isArray(left) && Array.isArray(right) && left.every(Number.isFinite) && right.every(Number.isFinite)) {
        let ordering = 0
        for (let i = 0; i < Math.min(left.length, right.length); i++) {
            if (left[i] !== right[i]) {
                ordering = left[i] < right[i] ? -1 : 1
                break
            }
        }
        if (ordering === 0) {
            ordering = Math.sign(left.length - right.length)
        }

        switch (operation) {
            case Operation.EQ:
                return ordering === 0
            case Operation.NOT_EQ:
                return ordering !== 0
            case Operation.GT:
                return ordering > 0
            case Operation.GT_EQ:
                return ordering >= 0
            case Operation.LT:
                return ordering < 0
            case Operation.LT_EQ:
                return ordering <= 0
        }
    }

    switch (operation) {
        case Operation.EQ:
            return left === right
        case Operation.NOT_EQ:
            return left !== right
        case Operation.GT:
            return left > right
        case Operation.GT_EQ:
            return left >= right
        case Operation.LT:
            return left < right
        case Operation.LT_EQ:
            return left <= right
        default:
            throw new HogVMException(`Invalid comparison operation: ${operation}`, 'contract')
    }
}

export function execSync(bytecode: any[] | VMState | Bytecodes, options?: ExecOptions): any {
    const response = exec(bytecode, options)
    if (response.finished) {
        return response.result
    }
    if (response.error) {
        throw response.error
    }
    throw new HogVMException('Unexpected async function call: ' + response.asyncFunctionName, 'contract')
}

export async function execAsync(bytecode: any[] | VMState | Bytecodes, options?: ExecOptions): Promise<ExecResult> {
    let vmState: VMState | undefined = undefined
    while (true) {
        const response = exec(vmState ?? bytecode, options)
        if (response.finished) {
            return response
        }
        if (response.error) {
            throw response.error
        }
        if (response.state && response.asyncFunctionName && response.asyncFunctionArgs) {
            vmState = response.state
            if (
                options?.asyncFunctions &&
                Object.prototype.hasOwnProperty.call(options.asyncFunctions, response.asyncFunctionName)
            ) {
                const result = await options?.asyncFunctions[response.asyncFunctionName](...response.asyncFunctionArgs)
                vmState.stack.push(result)
            } else if (Object.prototype.hasOwnProperty.call(ASYNC_STL, response.asyncFunctionName)) {
                const result = await ASYNC_STL[response.asyncFunctionName].fn(
                    response.asyncFunctionArgs,
                    response.asyncFunctionName,
                    options
                )
                vmState.stack.push(result)
            } else {
                throw new HogVMException('Invalid async function call: ' + response.asyncFunctionName, 'contract')
            }
        } else {
            throw new HogVMException('Invalid async function call', 'contract')
        }
    }
}

const isIndex = (value: unknown): boolean => Number.isInteger(value) && (value as number) >= 0

// GET_LOCAL/SET_LOCAL and TRY add these fields to bytecode operands and index JS arrays with the
// result, so a non-integer one reaches array properties such as `constructor`.
function hasValidFrames(state: VMState): boolean {
    return (
        Array.isArray(state.stack) &&
        (state.stackLength === undefined || (isIndex(state.stackLength) && state.stackLength <= state.stack.length)) &&
        Array.isArray(state.upvalues) &&
        state.upvalues.every((u) => isIndex(u?.id)) &&
        Array.isArray(state.callStack) &&
        state.callStack.every(
            (f) =>
                !!f &&
                isIndex(f.ip) &&
                isIndex(f.stackStart) &&
                (f.argCount === undefined || isIndex(f.argCount)) &&
                (f.chunk === undefined || typeof f.chunk === 'string') &&
                Array.isArray(f.closure?.upvalues) &&
                f.closure.upvalues.every(isIndex)
        ) &&
        Array.isArray(state.throwStack) &&
        state.throwStack.every((t) => !!t && isIndex(t.callStackLen) && isIndex(t.stackLen) && isIndex(t.catchIp))
    )
}

export function exec(input: any[] | VMState | Bytecodes, options?: ExecOptions): ExecResult {
    const startTime = Date.now()
    let vmState: VMState | undefined = undefined

    let bytecodes: Record<string, BytecodeEntry>
    if (!Array.isArray(input)) {
        if ('stack' in input) {
            if (!hasValidFrames(input)) {
                throw new HogVMException('Invalid call frame in VM state', 'contract')
            }
            vmState = input
        }
        bytecodes = (input as VMState).bytecode
            ? { root: { bytecode: (input as VMState).bytecode as any[] } }
            : input.bytecodes
    } else {
        bytecodes = { root: { bytecode: input } }
    }
    const rootBytecode = bytecodes.root.bytecode
    if (!rootBytecode || rootBytecode.length === 0 || (rootBytecode[0] !== '_h' && rootBytecode[0] !== '_H')) {
        throw new HogVMException("Invalid HogQL bytecode, must start with '_H'", 'contract')
    }
    const version = rootBytecode[0] === '_H' ? (rootBytecode[1] ?? 0) : 0

    let temp: any
    let temp2: any
    let tempArray: any[]
    let tempMap: Map<string, any> = new Map()

    const callables = new WeakSet<object>()
    const closures = new WeakSet<object>()
    const closureOf = (callable: HogCallable, upvalues?: number[]): HogClosure => {
        const closure = newHogClosure(callable, upvalues)
        closures.add(closure)
        return closure
    }

    const globalFunction = (name: unknown): HogCallable | undefined => {
        if (typeof name !== 'string') {
            return undefined
        }
        const native = (type: 'async' | 'stl', argCount: number): HogCallable =>
            newHogCallable(type, { name, argCount, upvalueCount: 0, ip: -1, chunk: type })
        if (options?.asyncFunctions && Object.hasOwn(options.asyncFunctions, name) && options.asyncFunctions[name]) {
            return native('async', 0)
        }
        if (Object.hasOwn(ASYNC_STL, name)) {
            return native('async', ASYNC_STL[name].maxArgs ?? 0)
        }
        if (Object.hasOwn(STL, name)) {
            return native('stl', STL[name].maxArgs ?? 0)
        }
        if (Object.hasOwn(BYTECODE_STL, name)) {
            const argCount = BYTECODE_STL[name][0].length
            return newHogCallable('stl', { name, argCount, upvalueCount: 0, ip: 0, chunk: `stl/${name}` })
        }
        return undefined
    }

    const chunkCode = (chunk: string): any[] | undefined => {
        if (chunk.startsWith('stl/') && Object.hasOwn(BYTECODE_STL, chunk.substring(4))) {
            return BYTECODE_STL[chunk.substring(4)][1]
        }
        return Object.hasOwn(bytecodes, chunk) ? bytecodes[chunk]?.bytecode : undefined
    }
    const sitesByChunk = new Map<string, ProgramSites | undefined>()
    const sitesOf = (chunk: string): ProgramSites | undefined => {
        if (!sitesByChunk.has(chunk)) {
            const code = chunkCode(chunk)
            sitesByChunk.set(chunk, Array.isArray(code) ? programSites(code) : undefined)
        }
        return sitesByChunk.get(chunk)
    }
    const startsInstruction = (saved: CallFrame): boolean => !!sitesOf(saved.chunk || 'root')?.starts.has(saved.ip)
    if (vmState && !vmState.callStack.every(startsInstruction)) {
        throw new HogVMException('Invalid call frame in VM state', 'contract')
    }

    const readsGlobal = (name: unknown): boolean =>
        Object.keys(bytecodes).some((chunk) => sitesOf(chunk)?.globalReads.has(name as string))
    const savedUpvalueIds = new Set(vmState?.upvalues.map((upvalue) => upvalue.id))
    function callableOfOlderState(callable: Record<string, any>, upvalues: any[]): HogCallable | undefined {
        const { name, chunk, ip } = callable
        if (callable.__hogCallable__ !== 'local') {
            return readsGlobal(name) ? globalFunction(name) : undefined
        }
        const site = typeof chunk === 'string' ? sitesOf(chunk)?.callables.get(ip) : undefined
        const fits =
            site &&
            site.argCount === callable.argCount &&
            site.upvalueCount === upvalues.length &&
            upvalues.every((id) => savedUpvalueIds.has(id))
        return fits ? newHogCallable('local', { ...site, ip, chunk }) : undefined
    }
    const savedByThisBuild = vmState?.stackLength !== undefined
    function restoreClosure(value: Record<string, any>): HogClosure | undefined {
        const { callable, upvalues } = value
        if (!value.__hogClosure__ || typeof callable !== 'object' || callable === null || !Array.isArray(upvalues)) {
            return undefined
        }
        const restored: HogCallable | undefined = savedByThisBuild ? callable : callableOfOlderState(callable, upvalues)
        return restored && closureOf(restored, upvalues.slice(0, restored.upvalueCount))
    }
    const restoreValue = (value: any): any => convertJSToHog(value, undefined, restoreClosure)
    const saveValue = (value: any): any => convertHogToJS(value, undefined, (holder) => closures.has(holder))
    const savedStackLength = vmState?.stackLength ?? Math.max((vmState?.stack.length ?? 0) - 1, 0)

    const asyncSteps = vmState ? vmState.asyncSteps : 0
    const syncDuration = vmState ? vmState.syncDuration : 0
    const sortedUpValues: HogUpValue[] = vmState
        ? vmState.upvalues.map((v) => ({ ...v, value: restoreValue(v.value) }))
        : []
    for (const upvalue of sortedUpValues) {
        if (!isHogUpValue(upvalue)) {
            throw new HogVMException('Invalid upvalue in VM state', 'contract')
        }
    }
    const upvaluesById: Record<number, HogUpValue> = {}
    for (const upvalue of sortedUpValues) {
        upvaluesById[upvalue.id] = upvalue
    }
    const stack: any[] = vmState
        ? vmState.stack.map((value, index) => (index < savedStackLength ? restoreValue(value) : convertJSToHog(value)))
        : []
    const memStack: number[] = stack.map((s) => calculateCost(s))
    const callStack: CallFrame[] = vmState ? vmState.callStack.map((v) => ({ ...v })) : []
    const declaredFunctions: Record<string, [number, number]> = vmState ? vmState.declaredFunctions : {}
    let memUsed = memStack.reduce((acc, val) => acc + val, 0)
    let maxMemUsed = Math.max(vmState ? vmState.maxMemUsed : 0, memUsed)
    const memLimit = options?.memoryLimit ?? DEFAULT_MAX_MEMORY
    let ops = vmState ? vmState.ops : 0
    const timeout = options?.timeout ?? DEFAULT_TIMEOUT_MS
    const maxAsyncSteps = options?.maxAsyncSteps ?? DEFAULT_MAX_ASYNC_STEPS
    const rootGlobals: Record<string, any> =
        bytecodes.root?.globals && options?.globals
            ? { ...bytecodes.root.globals, ...options.globals }
            : (bytecodes.root?.globals ?? options?.globals ?? {})

    if (callStack.length === 0) {
        callStack.push({
            ip: 0,
            chunk: 'root',
            stackStart: 0,
            argCount: 0,
            closure: newHogClosure(
                newHogCallable('local', {
                    name: '',
                    argCount: 0,
                    upvalueCount: 0,
                    ip: 1,
                    chunk: 'root',
                })
            ),
        } satisfies CallFrame)
    }
    const throwStack: ThrowFrame[] = vmState ? vmState.throwStack.filter((t) => t.callStackLen <= callStack.length) : []
    let frame: CallFrame = callStack[callStack.length - 1]
    let chunkBytecode: any[] = rootBytecode
    let chunkGlobals = rootGlobals
    let lastChunk = frame.chunk
    let lastTime = startTime

    const telemetry: Telemetry[] = [[startTime, lastChunk, 0, 'START', '']]

    const setChunkBytecode = (): void => {
        if (!frame.chunk || frame.chunk === 'root') {
            chunkBytecode = rootBytecode
            chunkGlobals = rootGlobals
        } else if (frame.chunk.startsWith('stl/') && Object.hasOwn(BYTECODE_STL, frame.chunk.substring(4))) {
            chunkBytecode = BYTECODE_STL[frame.chunk.substring(4)][1]
            chunkGlobals = {}
        } else if (bytecodes[frame.chunk]) {
            chunkBytecode = bytecodes[frame.chunk].bytecode
            chunkGlobals = bytecodes[frame.chunk].globals ?? {}
        } else if (options?.importBytecode) {
            const chunk = options.importBytecode(frame.chunk)
            if (chunk) {
                bytecodes[frame.chunk] = chunk // cache for later
                chunkBytecode = chunk.bytecode
                chunkGlobals = chunk.globals ?? {}
            } else {
                throw new HogVMException(`Unknown chunk: ${frame.chunk}`, 'contract')
            }
        } else {
            throw new HogVMException(`Unknown chunk: ${frame.chunk}`, 'contract')
        }
        if (frame.ip === 0 && (chunkBytecode[0] === '_H' || chunkBytecode[0] === '_h')) {
            // TODO: store chunkVersion
            frame.ip += chunkBytecode[0] === '_H' ? 2 : 1
        }
    }
    setChunkBytecode()

    function popStack(): any {
        if (stack.length === 0) {
            logTelemetry()
            throw new HogVMException('Invalid HogQL bytecode, stack is empty, can not pop', 'contract')
        }
        memUsed -= memStack.pop() ?? 0
        return stack.pop()
    }

    function memoryLimitExceeded(attempted: number): HogVMException {
        return new HogVMException(
            `Memory limit of ${memLimit} bytes exceeded. Tried to allocate ${attempted} bytes.`,
            'limit'
        )
    }

    function pushStack(value: any): any {
        memStack.push(calculateCost(value))
        memUsed += memStack[memStack.length - 1]
        maxMemUsed = Math.max(maxMemUsed, memUsed)
        if (memUsed > memLimit && memLimit > 0) {
            throw memoryLimitExceeded(memUsed)
        }
        return stack.push(value)
    }

    // pushStack charges a result after it is built, which is too late for a result the heap cannot hold.
    function callStlWithinMemory(stlFn: STLFunction, args: any[], name: string): any {
        if (stlFn.memoryCost && memLimit > 0) {
            const attempted = memUsed + stlFn.memoryCost(args)
            if (attempted > memLimit) {
                throw memoryLimitExceeded(attempted)
            }
        }
        return callStl(stlFn.fn, args, name, options)
    }

    function spliceStack2(start: number, deleteCount?: number): any[] {
        memUsed -= memStack.splice(start, deleteCount).reduce((acc, val) => acc + val, 0)
        return stack.splice(start, deleteCount)
    }

    function openUpvalueLocation(upvalue: HogUpValue): number {
        if (upvalue.location >= stack.length) {
            throw new HogVMException(`Invalid upvalue location: ${upvalue.location}`, 'contract')
        }
        return upvalue.location
    }

    function stackKeepFirstElements(count: number): any[] {
        if (count < 0 || stack.length < count) {
            throw new HogVMException('Stack underflow', 'contract')
        }
        for (let i = sortedUpValues.length - 1; i >= 0; i--) {
            if (sortedUpValues[i].location >= count) {
                if (!sortedUpValues[i].closed) {
                    sortedUpValues[i].closed = true
                    sortedUpValues[i].value = stack[sortedUpValues[i].location]
                }
            } else {
                // upvalues are sorted by location, so we can break early
                break
            }
        }
        memUsed -= memStack.splice(count).reduce((acc, val) => acc + val, 0)
        return stack.splice(count)
    }

    function unwindThrowStack(): void {
        while (throwStack.length > 0 && throwStack[throwStack.length - 1].callStackLen > callStack.length) {
            throwStack.pop()
        }
    }

    function next(): any {
        if (frame.ip >= chunkBytecode.length - 1) {
            throw new HogVMException('Unexpected end of bytecode', 'contract')
        }
        return chunkBytecode[++frame.ip]
    }

    function checkTimeout(): void {
        if (syncDuration + Date.now() - startTime > timeout) {
            throw new HogVMException(
                `Execution timed out after ${timeout / 1000} seconds. Performed ${ops} ops.`,
                'limit'
            )
        }
    }

    function getVMState(): VMState {
        return {
            bytecodes: bytecodes,
            stack: stack.map(saveValue),
            stackLength: stack.length,
            upvalues: sortedUpValues.map((v) => ({ ...v, value: saveValue(v.value) })),
            callStack: callStack.map((v) => ({
                ...v,
                closure: convertHogToJS(v.closure),
            })),
            throwStack,
            declaredFunctions,
            ops,
            asyncSteps,
            syncDuration: syncDuration + (Date.now() - startTime),
            maxMemUsed,
            telemetry: options?.telemetry ? telemetry : undefined,
        }
    }

    function captureUpValue(index: number): HogUpValue {
        for (let i = sortedUpValues.length - 1; i >= 0; i--) {
            if (sortedUpValues[i].location < index) {
                break
            }
            if (sortedUpValues[i].location === index) {
                return sortedUpValues[i]
            }
        }
        const createdUpValue = {
            __hogUpValue__: true,
            id: sortedUpValues.length + 1, // used to deduplicate post deserialization
            location: index,
            closed: false,
            value: null,
        } satisfies HogUpValue
        upvaluesById[createdUpValue.id] = createdUpValue
        sortedUpValues.push(createdUpValue)
        sortedUpValues.sort((a, b) => a.location - b.location)
        return createdUpValue
    }

    function regexMatch(): (regex: string, value: string) => boolean {
        if (!options?.external?.regex?.match) {
            throw new HogVMException('Set options.external.regex.match for RegEx support', 'contract')
        }
        return (regex: string, value: string): boolean => {
            if (!regex || !value) {
                return false
            }
            try {
                return !!options.external?.regex?.match(regex, value)
            } catch (error) {
                // The pattern is a value the program supplied, so a pattern the engine refuses is a data error.
                throw asDataError(error)
            }
        }
    }

    const logTelemetry = (): void => {
        const op = chunkBytecode[frame.ip]
        const newTime = new Date().getTime()
        let debug = ''
        if (op === Operation.CALL_LOCAL || op === Operation.GET_PROPERTY || op === Operation.GET_PROPERTY_NULLISH) {
            debug = String(stack[stack.length - 1])
        } else if (
            op === Operation.GET_GLOBAL ||
            op === Operation.CALL_GLOBAL ||
            op === Operation.STRING ||
            op === Operation.INTEGER ||
            op === Operation.FLOAT
        ) {
            debug = String(chunkBytecode[frame.ip + 1])
        }
        telemetry.push([
            newTime !== lastTime ? newTime - lastTime : 0,
            frame.chunk !== lastChunk ? frame.chunk : '',
            frame.ip,
            typeof chunkBytecode[frame.ip] === 'number'
                ? String(chunkBytecode[frame.ip]) +
                  (operations[chunkBytecode[frame.ip]] ? `/${operations[chunkBytecode[frame.ip]]}` : '')
                : '???',
            debug,
        ])
        lastChunk = frame.chunk
        lastTime = newTime
    }

    const nextOp = options?.telemetry
        ? () => {
              ops += 1
              logTelemetry()
              if ((ops & 31) === 0) {
                  checkTimeout()
              }
          }
        : () => {
              ops += 1
              if ((ops & 31) === 0) {
                  checkTimeout()
              }
          }

    try {
        while (true) {
            // Return or jump back to the previous call frame if ran out of bytecode to execute in this one
            if (frame.ip >= chunkBytecode.length) {
                const lastCallFrame = callStack.pop()
                unwindThrowStack()
                // Also ran out of call frames. We're done.
                if (!lastCallFrame || callStack.length === 0) {
                    return {
                        // Don't pop the stack if we're in repl mode
                        result: options?.repl ? undefined : stack.length > 0 ? popStack() : null,
                        finished: true,
                        state: getVMState(),
                    } satisfies ExecResult
                }
                stackKeepFirstElements(lastCallFrame.stackStart)
                pushStack(null)
                frame = callStack[callStack.length - 1]
                setChunkBytecode()
            }
            nextOp()
            switch (chunkBytecode[frame.ip]) {
                case null:
                    break
                case Operation.STRING:
                    pushStack(next())
                    break
                case Operation.FLOAT:
                    pushStack(next())
                    break
                case Operation.INTEGER:
                    pushStack(next())
                    break
                case Operation.TRUE:
                    pushStack(true)
                    break
                case Operation.FALSE:
                    pushStack(false)
                    break
                case Operation.NULL:
                    pushStack(null)
                    break
                case Operation.NOT:
                    pushStack(!popStack())
                    break
                case Operation.AND:
                    temp = next()
                    temp2 = true
                    for (let i = 0; i < temp; i++) {
                        temp2 = !!popStack() && temp2
                    }
                    pushStack(temp2)
                    break
                case Operation.OR:
                    temp = next()
                    temp2 = false
                    for (let i = 0; i < temp; i++) {
                        temp2 = !!popStack() || temp2
                    }
                    pushStack(temp2)
                    break
                case Operation.PLUS:
                    pushStack(Number(popStack()) + Number(popStack()))
                    break
                case Operation.MINUS:
                    pushStack(Number(popStack()) - Number(popStack()))
                    break
                case Operation.DIVIDE:
                    pushStack(Number(popStack()) / Number(popStack()))
                    break
                case Operation.MULTIPLY:
                    pushStack(Number(popStack()) * Number(popStack()))
                    break
                case Operation.MOD:
                    pushStack(Number(popStack()) % Number(popStack()))
                    break
                case Operation.EQ:
                    pushStack(compareValues(popStack(), popStack(), Operation.EQ))
                    break
                case Operation.NOT_EQ:
                    pushStack(compareValues(popStack(), popStack(), Operation.NOT_EQ))
                    break
                case Operation.GT:
                    pushStack(compareValues(popStack(), popStack(), Operation.GT))
                    break
                case Operation.GT_EQ:
                    pushStack(compareValues(popStack(), popStack(), Operation.GT_EQ))
                    break
                case Operation.LT:
                    pushStack(compareValues(popStack(), popStack(), Operation.LT))
                    break
                case Operation.LT_EQ:
                    pushStack(compareValues(popStack(), popStack(), Operation.LT_EQ))
                    break
                case Operation.LIKE:
                    pushStack(onValues(() => like(popStack(), popStack(), false, options?.external?.regex?.match)))
                    break
                case Operation.ILIKE:
                    pushStack(onValues(() => like(popStack(), popStack(), true, options?.external?.regex?.match)))
                    break
                case Operation.NOT_LIKE:
                    pushStack(!onValues(() => like(popStack(), popStack(), false, options?.external?.regex?.match)))
                    break
                case Operation.NOT_ILIKE:
                    pushStack(!onValues(() => like(popStack(), popStack(), true, options?.external?.regex?.match)))
                    break
                case Operation.IN:
                    temp = popStack()
                    pushStack(onValues(() => popStack().includes(temp)))
                    break
                case Operation.NOT_IN:
                    temp = popStack()
                    pushStack(!onValues(() => popStack().includes(temp)))
                    break
                case Operation.REGEX:
                    temp = popStack()
                    pushStack(regexMatch()(popStack(), temp))
                    break
                case Operation.NOT_REGEX:
                    temp = popStack()
                    pushStack(!regexMatch()(popStack(), temp))
                    break
                case Operation.IREGEX:
                    temp = popStack()
                    pushStack(regexMatch()('(?i)' + popStack(), temp))
                    break
                case Operation.NOT_IREGEX:
                    temp = popStack()
                    pushStack(!regexMatch()('(?i)' + popStack(), temp))
                    break
                case Operation.GET_GLOBAL: {
                    const count = next()
                    const chain = []
                    for (let i = 0; i < count; i++) {
                        chain.push(popStack())
                    }
                    if (chunkGlobals && Object.hasOwn(chunkGlobals, chain[0])) {
                        pushStack(convertJSToHog(getNestedValue(chunkGlobals, chain, true)))
                    } else if (chain.length == 1 && globalFunction(chain[0])) {
                        pushStack(closureOf(globalFunction(chain[0])!))
                    } else {
                        throw new HogVMException(`Global variable not found: ${chain.join('.')}`, 'contract')
                    }
                    break
                }
                case Operation.POP:
                    popStack()
                    break
                case Operation.CLOSE_UPVALUE:
                    stackKeepFirstElements(stack.length - 1)
                    break
                case Operation.RETURN: {
                    const result = popStack()
                    const lastCallFrame = callStack.pop()
                    unwindThrowStack()
                    if (callStack.length === 0 || !lastCallFrame) {
                        return {
                            result,
                            finished: true,
                            state: { ...getVMState(), bytecodes: {}, stack: [], callStack: [], upvalues: [] },
                        } satisfies ExecResult
                    }
                    const stackStart = lastCallFrame.stackStart
                    stackKeepFirstElements(stackStart)
                    pushStack(result)
                    frame = callStack[callStack.length - 1]
                    setChunkBytecode()
                    continue // resume the loop without incrementing frame.ip
                }
                case Operation.GET_LOCAL:
                    temp = callStack.length > 0 ? callStack[callStack.length - 1].stackStart : 0
                    pushStack(stack[next() + temp])
                    break
                case Operation.SET_LOCAL:
                    temp = (callStack.length > 0 ? callStack[callStack.length - 1].stackStart : 0) + next()
                    stack[temp] = popStack()
                    temp2 = memStack[temp]
                    memStack[temp] = calculateCost(stack[temp])
                    memUsed += memStack[temp] - temp2
                    maxMemUsed = Math.max(maxMemUsed, memUsed)
                    break
                case Operation.GET_PROPERTY:
                    temp = popStack() // property
                    pushStack(onValues(() => getNestedValue(popStack(), [temp])))
                    break
                case Operation.GET_PROPERTY_NULLISH:
                    temp = popStack() // property
                    pushStack(onValues(() => getNestedValue(popStack(), [temp], true)))
                    break
                case Operation.SET_PROPERTY:
                    temp = popStack() // value
                    temp2 = popStack() // field
                    onValues(() => setNestedValue(popStack(), [temp2], temp))
                    break
                case Operation.DICT:
                    temp = next() * 2 // number of elements to remove from the stack
                    tempArray = spliceStack2(stack.length - temp, temp)
                    tempMap = new Map()
                    for (let i = 0; i < tempArray.length; i += 2) {
                        tempMap.set(tempArray[i], tempArray[i + 1])
                    }
                    pushStack(tempMap)
                    break
                case Operation.ARRAY:
                    temp = next()
                    tempArray = spliceStack2(stack.length - temp, temp)
                    pushStack(tempArray)
                    break
                case Operation.TUPLE:
                    temp = next()
                    tempArray = spliceStack2(stack.length - temp, temp)
                    ;(tempArray as any).__isHogTuple = true
                    pushStack(tempArray)
                    break
                case Operation.JUMP:
                    temp = next()
                    frame.ip += temp
                    break
                case Operation.JUMP_IF_FALSE:
                    temp = next()
                    if (!popStack()) {
                        frame.ip += temp
                    }
                    break
                case Operation.JUMP_IF_STACK_NOT_NULL:
                    temp = next()
                    if (stack.length > 0 && stack[stack.length - 1] !== null) {
                        frame.ip += temp
                    }
                    break
                case Operation.DECLARE_FN: {
                    // DEPRECATED
                    const name = next()
                    const argCount = next()
                    const bodyLength = next()
                    declaredFunctions[name] = [frame.ip + 1, argCount]
                    frame.ip += bodyLength
                    break
                }
                case Operation.CALLABLE: {
                    const name = next()
                    const argCount = next()
                    const upvalueCount = next()
                    const bodyLength = next()
                    const callable = newHogCallable('local', {
                        name,
                        argCount,
                        upvalueCount,
                        ip: frame.ip + 1,
                        chunk: frame.chunk,
                    })
                    callables.add(callable)
                    pushStack(callable)
                    frame.ip += bodyLength
                    break
                }
                case Operation.CLOSURE: {
                    const callable = popStack()
                    if (!callables.has(callable)) {
                        throw new HogVMException(`Invalid callable: ${JSON.stringify(callable)}`, 'contract')
                    }
                    const upvalueCount = next()
                    const closureUpValues: number[] = []
                    if (upvalueCount !== callable.upvalueCount) {
                        throw new HogVMException(
                            `Invalid upvalue count. Expected ${callable.upvalueCount}, got ${upvalueCount}`,
                            'contract'
                        )
                    }
                    const stackStart = frame.stackStart
                    for (let i = 0; i < callable.upvalueCount; i++) {
                        const [isLocal, index] = [next(), next()]
                        if (isLocal) {
                            closureUpValues.push(captureUpValue(stackStart + index).id)
                        } else {
                            closureUpValues.push(frame.closure.upvalues[index])
                        }
                    }
                    pushStack(closureOf(callable, closureUpValues))
                    break
                }
                case Operation.GET_UPVALUE: {
                    const index = next()
                    if (index >= frame.closure.upvalues.length) {
                        throw new HogVMException(`Invalid upvalue index: ${index}`, 'contract')
                    }
                    const upvalue = upvaluesById[frame.closure.upvalues[index]]
                    if (!isHogUpValue(upvalue)) {
                        throw new HogVMException(`Invalid upvalue: ${upvalue}`, 'contract')
                    }
                    if (upvalue.closed) {
                        pushStack(upvalue.value)
                    } else {
                        pushStack(stack[openUpvalueLocation(upvalue)])
                    }
                    break
                }
                case Operation.SET_UPVALUE: {
                    const index = next()
                    if (index >= frame.closure.upvalues.length) {
                        throw new HogVMException(`Invalid upvalue index: ${index}`, 'contract')
                    }
                    const upvalue = upvaluesById[frame.closure.upvalues[index]]
                    if (!isHogUpValue(upvalue)) {
                        throw new HogVMException(`Invalid upvalue: ${upvalue}`, 'contract')
                    }
                    if (upvalue.closed) {
                        upvalue.value = popStack()
                    } else {
                        stack[openUpvalueLocation(upvalue)] = popStack()
                    }
                    break
                }
                case Operation.CALL_GLOBAL: {
                    checkTimeout()
                    const name = next()
                    temp = next() // args.length
                    if (Object.prototype.hasOwnProperty.call(declaredFunctions, name) && name !== 'toString') {
                        // This is for backwards compatibility. We use a closure on the stack with local functions now.
                        const [funcIp, argLen] = declaredFunctions[name]
                        frame.ip += 1 // advance for when we return
                        if (argLen > temp) {
                            for (let i = temp; i < argLen; i++) {
                                pushStack(null)
                            }
                        }
                        frame = {
                            ip: funcIp,
                            chunk: frame.chunk,
                            stackStart: stack.length - argLen,
                            argCount: argLen,
                            closure: newHogClosure(
                                newHogCallable('local', {
                                    name: name,
                                    argCount: argLen,
                                    upvalueCount: 0,
                                    ip: funcIp,
                                    chunk: frame.chunk,
                                })
                            ),
                        } satisfies CallFrame
                        setChunkBytecode()
                        callStack.push(frame)
                        continue // resume the loop without incrementing frame.ip
                    } else {
                        if (temp > stack.length) {
                            throw new HogVMException('Not enough arguments on the stack', 'contract')
                        }
                        if (temp > MAX_FUNCTION_ARGS_LENGTH) {
                            throw new HogVMException('Too many arguments', 'contract')
                        }

                        if (name === 'import') {
                            const args =
                                version === 0
                                    ? Array(temp)
                                          .fill(null)
                                          .map(() => popStack())
                                    : stackKeepFirstElements(stack.length - temp)
                            if (args.length !== 1) {
                                throw new HogVMException(`Function ${name} requires exactly 1 argument`, 'contract')
                            }
                            frame.ip += 1 // advance for when we return
                            frame = {
                                ip: 0,
                                chunk: args[0],
                                stackStart: stack.length,
                                argCount: 0,
                                closure: newHogClosure(
                                    newHogCallable('local', {
                                        name: args[0],
                                        argCount: 0,
                                        upvalueCount: 0,
                                        ip: 0,
                                        chunk: args[0],
                                    })
                                ),
                            } satisfies CallFrame
                            setChunkBytecode()
                            callStack.push(frame)
                            continue // resume the loop without incrementing frame.ip
                        } else if (
                            options?.functions &&
                            Object.hasOwn(options.functions, name) &&
                            options.functions[name]
                        ) {
                            const args =
                                version === 0
                                    ? Array(temp)
                                          .fill(null)
                                          .map(() => popStack())
                                    : stackKeepFirstElements(stack.length - temp)
                            pushStack(convertJSToHog(options.functions[name](...args.map((v) => convertHogToJS(v)))))
                        } else if (
                            name !== 'toString' &&
                            ((options?.asyncFunctions &&
                                Object.hasOwn(options.asyncFunctions, name) &&
                                options.asyncFunctions[name]) ||
                                Object.hasOwn(ASYNC_STL, name))
                        ) {
                            if (asyncSteps >= maxAsyncSteps) {
                                throw new HogVMException(
                                    `Exceeded maximum number of async steps: ${maxAsyncSteps}`,
                                    'limit'
                                )
                            }

                            const args =
                                version === 0
                                    ? Array(temp)
                                          .fill(null)
                                          .map(() => popStack())
                                    : stackKeepFirstElements(stack.length - temp)

                            frame.ip += 1 // resume at the next address after async returns

                            return {
                                result: undefined,
                                finished: false,
                                asyncFunctionName: name,
                                asyncFunctionArgs: args.map((v) => convertHogToJS(v)),
                                state: {
                                    ...getVMState(),
                                    asyncSteps: asyncSteps + 1,
                                },
                            } satisfies ExecResult
                        } else if (Object.hasOwn(STL, name)) {
                            const stlFn = STL[name]
                            if (stlFn.minArgs !== undefined && temp < stlFn.minArgs) {
                                throw new HogVMException(
                                    `Function ${name} requires at least ${stlFn.minArgs} arguments`,
                                    'contract'
                                )
                            }
                            if (stlFn.maxArgs !== undefined && temp > stlFn.maxArgs) {
                                throw new HogVMException(
                                    `Function ${name} requires at most ${stlFn.maxArgs} arguments`,
                                    'contract'
                                )
                            }
                            const args =
                                version === 0
                                    ? Array(temp)
                                          .fill(null)
                                          .map(() => popStack())
                                    : stackKeepFirstElements(stack.length - temp)
                            pushStack(callStlWithinMemory(stlFn, args, name))
                        } else if (Object.hasOwn(BYTECODE_STL, name)) {
                            const argNames = BYTECODE_STL[name][0]
                            if (argNames.length !== temp) {
                                throw new HogVMException(
                                    `Function ${name} requires exactly ${argNames.length} arguments`,
                                    'contract'
                                )
                            }
                            frame.ip += 1 // advance for when we return
                            frame = {
                                ip: 0,
                                chunk: `stl/${name}`,
                                stackStart: stack.length - temp,
                                argCount: temp,
                                closure: newHogClosure(
                                    newHogCallable('stl', {
                                        name,
                                        argCount: temp,
                                        upvalueCount: 0,
                                        ip: 0,
                                        chunk: `stl/${name}`,
                                    })
                                ),
                            } satisfies CallFrame
                            setChunkBytecode()
                            callStack.push(frame)
                            if (callStack.length > CALLSTACK_LENGTH) {
                                throw new HogVMException(
                                    `Call stack exceeded maximum length of ${CALLSTACK_LENGTH}`,
                                    'limit'
                                )
                            }
                            continue // resume the loop without incrementing frame.ip
                        } else {
                            throw new HogVMException(`Unsupported function call: ${name}`, 'contract')
                        }
                    }
                    break
                }
                case Operation.CALL_LOCAL: {
                    checkTimeout()
                    const closure = popStack()
                    if (!closures.has(closure)) {
                        throw new HogVMException(`Invalid closure: ${JSON.stringify(closure)}`, 'contract')
                    }
                    temp = next() // args.length
                    if (temp > stack.length) {
                        throw new HogVMException('Not enough arguments on the stack', 'contract')
                    }
                    if (temp > MAX_FUNCTION_ARGS_LENGTH) {
                        throw new HogVMException('Too many arguments', 'contract')
                    }
                    if (closure.callable.__hogCallable__ === 'local') {
                        if (closure.callable.argCount > temp) {
                            for (let i = temp; i < closure.callable.argCount; i++) {
                                pushStack(null)
                            }
                        } else if (closure.callable.argCount < temp) {
                            throw new HogVMException(
                                `Too many arguments. Passed ${temp}, expected ${closure.callable.argCount}`,
                                'contract'
                            )
                        }
                        frame.ip += 1 // advance for when we return
                        frame = {
                            ip: closure.callable.ip,
                            chunk: closure.callable.chunk,
                            stackStart: stack.length - closure.callable.argCount,
                            argCount: closure.callable.argCount,
                            closure,
                        } satisfies CallFrame
                        setChunkBytecode()
                        callStack.push(frame)
                        if (callStack.length > CALLSTACK_LENGTH) {
                            throw new HogVMException(
                                `Call stack exceeded maximum length of ${CALLSTACK_LENGTH}`,
                                'limit'
                            )
                        }
                        continue // resume the loop without incrementing frame.ip
                    } else if (closure.callable.__hogCallable__ === 'stl') {
                        if (!closure.callable.name || !Object.hasOwn(STL, closure.callable.name)) {
                            throw new HogVMException(`Unsupported function call: ${closure.callable.name}`, 'contract')
                        }
                        const stlFn = STL[closure.callable.name]
                        if (stlFn.minArgs !== undefined && temp < stlFn.minArgs) {
                            throw new HogVMException(
                                `Function ${closure.callable.name} requires at least ${stlFn.minArgs} arguments`,
                                'contract'
                            )
                        }
                        if (stlFn.maxArgs !== undefined && temp > stlFn.maxArgs) {
                            throw new HogVMException(
                                `Function ${closure.callable.name} requires at most ${stlFn.maxArgs} arguments`,
                                'contract'
                            )
                        }
                        const args = Array(temp)
                            .fill(null)
                            .map(() => popStack())
                        if (version > 0) {
                            args.reverse()
                        }
                        if (stlFn.maxArgs !== undefined && args.length < stlFn.maxArgs) {
                            for (let i = args.length; i < stlFn.maxArgs; i++) {
                                args.push(null)
                            }
                        }
                        pushStack(callStlWithinMemory(stlFn, args, closure.callable.name))
                    } else if (closure.callable.__hogCallable__ === 'async') {
                        if (asyncSteps >= maxAsyncSteps) {
                            throw new HogVMException(
                                `Exceeded maximum number of async steps: ${maxAsyncSteps}`,
                                'limit'
                            )
                        }
                        const args = Array(temp)
                            .fill(null)
                            .map(() => popStack())
                        frame.ip += 1
                        return {
                            result: undefined,
                            finished: false,
                            asyncFunctionName: closure.callable.name,
                            asyncFunctionArgs: args.map((v) => convertHogToJS(v)),
                            state: {
                                ...getVMState(),
                                asyncSteps: asyncSteps + 1,
                            },
                        } satisfies ExecResult
                    } else {
                        throw new HogVMException(`Unsupported function call: ${closure.callable.name}`, 'contract')
                    }
                    break
                }
                case Operation.TRY:
                    throwStack.push({
                        callStackLen: callStack.length,
                        stackLen: stack.length,
                        catchIp: frame.ip + 1 + next(),
                    })
                    break
                case Operation.POP_TRY:
                    if (throwStack.length > 0) {
                        throwStack.pop()
                    } else {
                        throw new HogVMException('Invalid operation POP_TRY: no try block to pop', 'contract')
                    }
                    break
                case Operation.THROW: {
                    const exception = popStack()
                    if (!isHogError(exception)) {
                        throw new HogVMException('Can not throw: value is not of type Error')
                    }
                    if (throwStack.length > 0) {
                        const { callStackLen, stackLen, catchIp } = throwStack.pop()!
                        stackKeepFirstElements(stackLen)
                        memUsed -= memStack.splice(stackLen).reduce((acc, val) => acc + val, 0)
                        callStack.splice(callStackLen)
                        pushStack(exception)
                        frame = callStack[callStack.length - 1]
                        setChunkBytecode()
                        frame.ip = catchIp
                        continue // resume the loop without incrementing frame.ip
                    } else {
                        throw new UncaughtHogVMException(exception.type, exception.message, exception.payload)
                    }
                }
                default:
                    throw new HogVMException(
                        `Unexpected node while running bytecode in chunk "${frame.chunk}": ${chunkBytecode[frame.ip]}`,
                        'contract'
                    )
            }

            // use "continue" to skip this frame.ip auto-increment
            frame.ip++
        }
    } catch (e) {
        return {
            result: null,
            finished: false,
            error: e,
            state: getVMState(),
        } satisfies ExecResult
    }
}
