import { ConditionalFormattingRule } from '~/queries/schema/schema-general'

import { FORMATTING_TEMPLATES } from './types'

// Opcode numbers from common/hogvm/typescript/src/operation.ts. The frontend loads the VM lazily, so they're copied.
const GET_GLOBAL = 1
const CALL_GLOBAL = 2
const AND = 3
const OR = 4
const NOT = 5
const TRUE = 29
const FALSE = 30
const NULL = 31
const STRING = 32
const INTEGER = 33
const FLOAT = 34
const POP = 35
const GET_LOCAL = 36
const RETURN = 38
const JUMP = 39
const JUMP_IF_FALSE = 40
const ARRAY = 43
const TUPLE = 44
const GET_PROPERTY = 45
// What the compiler emits for ifNull(a, b): jumps past b when a is not null, leaving a on the stack.
const JUMP_IF_STACK_NOT_NULL = 47
const GET_PROPERTY_NULLISH = 48

const BINARY_OPS = new Set([6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26])

const FUNCTION_ARG_COUNTS = new Map<unknown, [min: number, max: number]>([
    ['match', [2, 2]],
    ['like', [2, 2]],
    ['ilike', [2, 2]],
    ['position', [2, 3]],
    ['replaceAll', [3, 3]],
    ['splitByString', [2, 3]],
    ['startsWith', [2, 2]],
    ['length', [1, 1]],
    ['lower', [1, 1]],
    ['upper', [1, 1]],
    ['trim', [1, 2]],
    ['toString', [1, 1]],
    ['toInt', [1, 1]],
    ['toFloat', [1, 1]],
    ['round', [1, 2]],
    ['floor', [1, 2]],
    ['empty', [1, 1]],
    ['notEmpty', [1, 1]],
    ['isNull', [1, 1]],
    ['ifNull', [2, 2]],
])

// Any other allowed function can hand back its argument, such as `trim` of a list.
const PLAIN_RESULT_FUNCTIONS = new Set<unknown>([
    'match',
    'like',
    'ilike',
    'position',
    'replaceAll',
    'startsWith',
    'lower',
    'upper',
    'toString',
    'toInt',
    'toFloat',
    'round',
    'floor',
    'empty',
    'notEmpty',
    'isNull',
])

const MAX_PROGRAM_LENGTH = 512
const MAX_STRING_LENGTH = 1000
const MAX_STACK_DEPTH = 32
const MAX_TEXT_GROWTH = 10_000

/**
 * Replaces the VM's own `replaceAll` for formatting rules. An empty search string inserts the replacement between
 * every character, so a few nested calls could otherwise build a string large enough to hang the tab. The
 * replacement is literal, as on the server: the browser's own would expand `$&` and similar into matched text.
 */
function replaceAllWithinLimit(text: unknown, search: unknown, replacement: unknown): unknown {
    if (text === null || text === undefined) {
        return null
    }
    if (typeof text !== 'string') {
        throw new Error('replaceAll needs a string')
    }
    const find = String(search)
    const replaceWith = String(replacement)
    const matches = find === '' ? text.length + 1 : text.split(find).length - 1
    if (matches * (replaceWith.length - find.length) > MAX_TEXT_GROWTH) {
        throw new Error('replaceAll result is too long')
    }
    return text.replaceAll(find, () => replaceWith)
}

export const FORMATTING_FUNCTIONS: Record<string, (...args: any[]) => unknown> = { replaceAll: replaceAllWithinLimit }

/** What a stack slot can hold. A list only ever holds plain values, because the VM walks a list nested in itself once per copy. */
type Kind = 'integer' | 'scalar' | 'list'

interface Instruction {
    start: number
    parts: unknown[]
    pops: number
    /** The kind this pushes, or null to refuse the program. `popped` is deepest first. */
    push?: (popped: Kind[], stack: Kind[]) => Kind | null
    jump?: { offset: number; conditional: boolean }
    ends?: boolean
}

const scalar = (): Kind => 'scalar'
const listOrScalar = (kinds: Kind[]): Kind => (kinds.includes('list') ? 'list' : 'scalar')

function mergeKinds(a: Kind[], b: Kind[]): Kind[] | null {
    if (a.length !== b.length) {
        return null
    }
    return a.map((kind, index) => (kind === b[index] ? kind : listOrScalar([kind, b[index]])))
}

function isCount(value: unknown): value is number {
    return Number.isSafeInteger(value) && (value as number) >= 0
}

function decode(bytecode: unknown[]): Instruction[] | null {
    const instructions: Instruction[] = []
    let ip = 2
    while (ip < bytecode.length) {
        const start = ip
        const op = bytecode[ip]
        const operand = bytecode[ip + 1]
        let instruction: Omit<Instruction, 'start'>
        if (op === STRING) {
            if (typeof operand !== 'string' || operand.length > MAX_STRING_LENGTH) {
                return null
            }
            // A global read is only allowed as a fused pair, so no jump can land between the name and the read.
            if (bytecode[ip + 2] === GET_GLOBAL) {
                const chainLength = bytecode[ip + 3]
                if (!isCount(chainLength) || chainLength < 1 || (operand !== 'value' && operand !== 'input')) {
                    return null
                }
                instruction = {
                    parts: [STRING, operand, GET_GLOBAL, chainLength],
                    pops: chainLength - 1,
                    push: (popped) => (popped.every((kind) => kind === 'integer') ? 'list' : null),
                }
            } else {
                instruction = { parts: [STRING, operand], pops: 0, push: scalar }
            }
        } else if (op === INTEGER) {
            if (!Number.isSafeInteger(operand)) {
                return null
            }
            const next = bytecode[ip + 2]
            if (next === GET_PROPERTY || next === GET_PROPERTY_NULLISH) {
                instruction = { parts: [INTEGER, operand, next], pops: 1, push: listOrScalar }
            } else {
                instruction = { parts: [INTEGER, operand], pops: 0, push: () => 'integer' }
            }
        } else if (op === FLOAT) {
            if (typeof operand !== 'number' || !Number.isFinite(operand)) {
                return null
            }
            instruction = { parts: [FLOAT, operand], pops: 0, push: scalar }
        } else if (op === TRUE || op === FALSE || op === NULL) {
            instruction = { parts: [op], pops: 0, push: scalar }
        } else if (op === NOT) {
            instruction = { parts: [NOT], pops: 1, push: scalar }
        } else if (typeof op === 'number' && BINARY_OPS.has(op)) {
            instruction = { parts: [op], pops: 2, push: scalar }
        } else if (op === AND || op === OR) {
            if (!isCount(operand) || operand < 1) {
                return null
            }
            instruction = { parts: [op, operand], pops: operand, push: scalar }
        } else if (op === ARRAY || op === TUPLE) {
            if (!isCount(operand)) {
                return null
            }
            instruction = {
                parts: [op, operand],
                pops: operand,
                push: (popped) => (popped.includes('list') ? null : 'list'),
            }
        } else if (op === CALL_GLOBAL) {
            const argCount = bytecode[ip + 2]
            const argRange = FUNCTION_ARG_COUNTS.get(operand)
            if (!argRange || !isCount(argCount) || argCount < argRange[0] || argCount > argRange[1]) {
                return null
            }
            instruction = {
                parts: [CALL_GLOBAL, operand, argCount],
                pops: argCount,
                push:
                    operand === 'splitByString'
                        ? () => 'list'
                        : PLAIN_RESULT_FUNCTIONS.has(operand)
                          ? scalar
                          : listOrScalar,
            }
        } else if (op === GET_LOCAL) {
            if (!isCount(operand)) {
                return null
            }
            instruction = { parts: [GET_LOCAL, operand], pops: 0, push: (_, stack) => stack[operand] ?? null }
        } else if (op === POP) {
            instruction = { parts: [POP], pops: 1 }
        } else if (op === RETURN) {
            instruction = { parts: [RETURN], pops: 1, ends: true }
        } else if (op === JUMP || op === JUMP_IF_FALSE || op === JUMP_IF_STACK_NOT_NULL) {
            if (!isCount(operand)) {
                return null
            }
            const conditional = op !== JUMP
            instruction = {
                parts: [op, operand],
                pops: op === JUMP_IF_FALSE ? 1 : 0,
                jump: { offset: operand, conditional },
            }
        } else {
            return null
        }
        if (start + instruction.parts.length > bytecode.length) {
            return null
        }
        instructions.push({ start, ...instruction })
        ip += instruction.parts.length
    }
    return instructions
}

/**
 * Rebuilds a stored formatting program from scratch, or returns null when it isn't one we can vouch for.
 *
 * Only straight-line expressions over `value` and `input` pass, plus forward jumps for if/else, so every program
 * finishes. Whatever passes is re-emitted from the parsed instructions, so the VM never sees the stored array itself.
 */
export function rebuildFormattingBytecode(bytecode: unknown): unknown[] | null {
    if (!Array.isArray(bytecode) || bytecode.length > MAX_PROGRAM_LENGTH || bytecode[0] !== '_H' || bytecode[1] !== 1) {
        return null
    }
    const instructions = decode(bytecode)
    if (!instructions || instructions.length === 0) {
        return null
    }

    const indexByStart = new Map(instructions.map((instruction, index) => [instruction.start, index]))
    const end = instructions.length
    // Every jump goes forward, so all paths into an instruction are merged before it is checked.
    const stacks: (Kind[] | undefined)[] = new Array(end + 1)
    stacks[0] = []
    const flowTo = (target: number, stack: Kind[]): boolean => {
        const merged = stacks[target] ? mergeKinds(stacks[target], stack) : stack
        stacks[target] = merged ?? undefined
        return merged !== null
    }

    for (let index = 0; index < end; index++) {
        const instruction = instructions[index]
        const stack = stacks[index]
        if (!stack) {
            continue
        }
        if (instruction.pops > stack.length) {
            return null
        }
        const after = stack.slice(0, stack.length - instruction.pops)
        if (instruction.push) {
            const kind = instruction.push(stack.slice(stack.length - instruction.pops), stack)
            if (!kind) {
                return null
            }
            after.push(kind)
        }
        if (after.length > MAX_STACK_DEPTH) {
            return null
        }
        if (instruction.jump) {
            // The VM adds the offset to the operand's address and then steps past it.
            const target = instruction.start + 2 + instruction.jump.offset
            const targetIndex = target === bytecode.length ? end : indexByStart.get(target)
            if (targetIndex === undefined || targetIndex <= index || !flowTo(targetIndex, after)) {
                return null
            }
            if (instruction.jump.conditional && !flowTo(index + 1, after)) {
                return null
            }
        } else if (!instruction.ends && !flowTo(index + 1, after)) {
            return null
        }
    }

    return ['_H', 1, ...instructions.flatMap((instruction) => instruction.parts)]
}

export function formattingRuleBytecode(rule: ConditionalFormattingRule): unknown[] | null {
    const template = FORMATTING_TEMPLATES.find((t) => t.id === rule.templateId)
    const stored: unknown = rule.bytecode
    const storedIsEmpty = stored === undefined || stored === null || (Array.isArray(stored) && stored.length === 0)
    if (template && storedIsEmpty) {
        return template.bytecode
    }
    // A template's own program stands in for stored code that fails the check, as the editor does on open.
    return rebuildFormattingBytecode(stored) ?? template?.bytecode ?? null
}
