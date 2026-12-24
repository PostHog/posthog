import { Operation } from './operation'

export interface CallableSite {
    name: string
    argCount: number
    upvalueCount: number
}

const OPERAND_COUNTS: Record<Operation, number> = {
    [Operation.GET_GLOBAL]: 1,
    [Operation.CALL_GLOBAL]: 2,
    [Operation.AND]: 1,
    [Operation.OR]: 1,
    [Operation.NOT]: 0,
    [Operation.PLUS]: 0,
    [Operation.MINUS]: 0,
    [Operation.MULTIPLY]: 0,
    [Operation.DIVIDE]: 0,
    [Operation.MOD]: 0,
    [Operation.EQ]: 0,
    [Operation.NOT_EQ]: 0,
    [Operation.GT]: 0,
    [Operation.GT_EQ]: 0,
    [Operation.LT]: 0,
    [Operation.LT_EQ]: 0,
    [Operation.LIKE]: 0,
    [Operation.ILIKE]: 0,
    [Operation.NOT_LIKE]: 0,
    [Operation.NOT_ILIKE]: 0,
    [Operation.IN]: 0,
    [Operation.NOT_IN]: 0,
    [Operation.REGEX]: 0,
    [Operation.NOT_REGEX]: 0,
    [Operation.IREGEX]: 0,
    [Operation.NOT_IREGEX]: 0,
    [Operation.IN_COHORT]: 0,
    [Operation.NOT_IN_COHORT]: 0,
    [Operation.TRUE]: 0,
    [Operation.FALSE]: 0,
    [Operation.NULL]: 0,
    [Operation.STRING]: 1,
    [Operation.INTEGER]: 1,
    [Operation.FLOAT]: 1,
    [Operation.POP]: 0,
    [Operation.GET_LOCAL]: 1,
    [Operation.SET_LOCAL]: 1,
    [Operation.RETURN]: 0,
    [Operation.JUMP]: 1,
    [Operation.JUMP_IF_FALSE]: 1,
    [Operation.DECLARE_FN]: 3,
    [Operation.DICT]: 1,
    [Operation.ARRAY]: 1,
    [Operation.TUPLE]: 1,
    [Operation.GET_PROPERTY]: 0,
    [Operation.SET_PROPERTY]: 0,
    [Operation.JUMP_IF_STACK_NOT_NULL]: 1,
    [Operation.GET_PROPERTY_NULLISH]: 0,
    [Operation.THROW]: 0,
    [Operation.TRY]: 1,
    [Operation.POP_TRY]: 0,
    [Operation.CALLABLE]: 4,
    [Operation.CLOSURE]: 1,
    [Operation.CALL_LOCAL]: 1,
    [Operation.GET_UPVALUE]: 1,
    [Operation.SET_UPVALUE]: 1,
    [Operation.CLOSE_UPVALUE]: 0,
}

const isCount = (value: unknown): value is number => Number.isInteger(value) && (value as number) >= 0

function firstInstruction(bytecode: any[]): number {
    if (bytecode[0] === '_H') {
        return 2
    }
    return bytecode[0] === '_h' ? 1 : 0
}

export interface ProgramSites {
    callables: Map<number, CallableSite>
    globalReads: Set<string>
    starts: Set<number>
}

export function programSites(bytecode: any[]): ProgramSites {
    const callables = new Map<number, CallableSite>()
    const globalReads = new Set<string>()
    const starts = new Set<number>()
    let ip = firstInstruction(bytecode)
    while (ip < bytecode.length) {
        const operation = bytecode[ip]
        if (typeof operation !== 'number' || !Object.hasOwn(OPERAND_COUNTS, operation)) {
            break
        }
        starts.add(ip)
        let operands = OPERAND_COUNTS[operation as Operation]
        if (operation === Operation.CLOSURE) {
            const upvalueCount = bytecode[ip + 1]
            if (!isCount(upvalueCount)) {
                break
            }
            operands += upvalueCount * 2
        } else if (operation === Operation.CALLABLE) {
            const [name, argCount, upvalueCount] = bytecode.slice(ip + 1, ip + 4)
            if (isCount(argCount) && isCount(upvalueCount)) {
                callables.set(ip + 1 + operands, { name, argCount, upvalueCount })
            }
        } else if (operation === Operation.GET_GLOBAL && bytecode[ip + 1] === 1) {
            globalReads.add(bytecode[ip - 1])
        }
        ip += 1 + operands
    }
    if (ip === bytecode.length) {
        starts.add(ip)
    }
    return { callables, globalReads, starts }
}
