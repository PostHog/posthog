import { RE2JS } from 're2js'

import { execHog } from 'lib/hog'

import { ConditionalFormattingRule } from '~/queries/schema/schema-general'

import { conditionalFormattingColor } from './conditionalFormatting'
import { FORMATTING_FUNCTIONS, rebuildFormattingBytecode } from './conditionalFormattingBytecode'
import { ColumnScalar, FORMATTING_TEMPLATES } from './types'

// Compiled from the Hog in each name with posthog.hogql.compiler.bytecode.create_bytecode.
const CUSTOM_PROGRAMS: [string, unknown[], { value: unknown; input: unknown }, unknown][] = [
    ["value like '%ok%'", ['_H', 1, 32, '%ok%', 32, 'value', 1, 1, 17, 38], { value: 'is ok', input: '' }, true],
    [
        'position(value, input) > 0',
        ['_H', 1, 33, 0, 32, 'value', 1, 1, 32, 'input', 1, 1, 2, 'position', 2, 13, 38],
        { value: 'abc', input: 'b' },
        true,
    ],
    [
        'value >= 1.5 and value < 3',
        ['_H', 1, 34, 1.5, 32, 'value', 1, 1, 14, 33, 3, 32, 'value', 1, 1, 15, 3, 2, 38],
        { value: 2, input: '' },
        true,
    ],
    [
        'ifNull(value, 0) > 0',
        ['_H', 1, 33, 0, 32, 'value', 1, 1, 47, 3, 35, 33, 0, 13, 38],
        { value: 5, input: '' },
        true,
    ],
    [
        'ifNull(value, 0) > 0 on an empty cell',
        ['_H', 1, 33, 0, 32, 'value', 1, 1, 47, 3, 35, 33, 0, 13, 38],
        { value: null, input: '' },
        false,
    ],
    [
        'match(value, input)',
        ['_H', 1, 32, 'value', 1, 1, 32, 'input', 1, 1, 2, 'match', 2, 38],
        { value: 'a1', input: '^a\\d$' },
        true,
    ],
    [
        "toFloat(splitByString('/', value)[1]) >= toFloat(input)",
        [
            '_H',
            1,
            32,
            'input',
            1,
            1,
            2,
            'toFloat',
            1,
            32,
            '/',
            32,
            'value',
            1,
            1,
            2,
            'splitByString',
            2,
            33,
            1,
            45,
            2,
            'toFloat',
            1,
            14,
            38,
        ],
        { value: '7/10', input: '5' },
        true,
    ],
    [
        "let s := toString(value); if (position(s, 'x') == 0) { return false }; return toFloat(replaceAll(s, ',', '')) <= toFloat(input)",
        [
            '_H',
            1,
            32,
            'value',
            1,
            1,
            2,
            'toString',
            1,
            33,
            0,
            36,
            0,
            32,
            'x',
            2,
            'position',
            2,
            11,
            40,
            2,
            30,
            38,
            32,
            'input',
            1,
            1,
            2,
            'toFloat',
            1,
            36,
            0,
            32,
            ',',
            32,
            '',
            2,
            'replaceAll',
            3,
            2,
            'toFloat',
            1,
            16,
            38,
            35,
        ],
        { value: '1,0x', input: '2000' },
        true,
    ],
    [
        'if (value > 10) { return true } else { return value == input }',
        ['_H', 1, 33, 10, 32, 'value', 1, 1, 13, 40, 4, 29, 38, 39, 10, 32, 'input', 1, 1, 32, 'value', 1, 1, 11, 38],
        { value: 4, input: 4 },
        true,
    ],
    [
        "lower(value) in ('a', 'b')",
        ['_H', 1, 32, 'a', 32, 'b', 44, 2, 32, 'value', 1, 1, 2, 'lower', 1, 21, 38],
        { value: 'B', input: '' },
        true,
    ],
    [
        'value[-1] == input',
        ['_H', 1, 32, 'input', 1, 1, 32, 'value', 1, 1, 33, -1, 45, 11, 38],
        { value: [1, 2, 3], input: 3 },
        true,
    ],
    // Older compilers read a nested value as one global chain.
    [
        'value.2.1 >= input',
        ['_H', 1, 32, 'input', 1, 1, 33, 1, 33, 2, 32, 'value', 1, 3, 14, 38],
        { value: [[0], [5, 7]], input: 4 },
        true,
    ],
]

const REJECTED_PROGRAMS: [string, unknown][] = [
    ['while loop', ['_H', 1, 33, 0, 33, 3, 36, 0, 15, 40, 9, 33, 1, 36, 0, 6, 37, 0, 39, -16, 29, 38, 35]],
    ['function and closure', ['_H', 1, 52, 'f', 0, 0, 2, 29, 38, 53, 0, 36, 0, 54, 0, 38, 35]],
    ['backward jump', ['_H', 1, 29, 39, -3]],
    ['backward jump that keeps the stack balanced', ['_H', 1, 29, 35, 39, -4]],
    ['backward jump through a huge offset', ['_H', 1, 29, 39, -Number.MAX_SAFE_INTEGER]],
    ['jump into an operand', ['_H', 1, 39, 1, 32, 'value', 1, 1, 38]],
    ['jump between a global name and its read', ['_H', 1, 32, 'event', 39, 2, 32, 'value', 1, 1, 38]],
    ['jump past the end', ['_H', 1, 39, 5, 29, 38]],
    ['fractional jump', ['_H', 1, 29, 40, 0.5, 29, 38]],
    ['jump offset as a string', ['_H', 1, 29, 40, '1', 29, 38]],
    ['branches that disagree on stack depth', ['_H', 1, 29, 40, 1, 29, 29, 38]],
    ['another global', ['_H', 1, 32, 'event', 1, 1, 38]],
    ['a global chain with a text key', ['_H', 1, 32, 'constructor', 32, 'value', 1, 2, 38]],
    [
        'a global chain whose key is text on one branch',
        ['_H', 1, 29, 40, 4, 33, 1, 39, 2, 32, 'k', 32, 'value', 1, 2, 38],
    ],
    ['a list inside a list', ['_H', 1, 33, 1, 43, 1, 43, 1, 38]],
    ['a list built from a copied list', ['_H', 1, 33, 1, 43, 1, 36, 0, 36, 0, 43, 2, 38, 35]],
    ['a list holding the cell value', ['_H', 1, 32, 'value', 1, 1, 43, 1, 38]],
    ['a list passed through trim into a list', ['_H', 1, 33, 1, 43, 1, 2, 'trim', 1, 36, 0, 36, 0, 43, 2, 38]],
    [
        'a split passed through trim into a list',
        ['_H', 1, 32, 'a', 32, 'b', 2, 'splitByString', 2, 2, 'trim', 1, 36, 0, 36, 0, 43, 2, 38],
    ],
    ['the cell value passed through ifNull into a list', ['_H', 1, 29, 32, 'value', 1, 1, 2, 'ifNull', 2, 43, 1, 38]],
    ['a property by name', ['_H', 1, 32, 'value', 1, 1, 32, 'constructor', 45, 38]],
    ['a function not on the list', ['_H', 1, 32, 'value', 1, 1, 2, 'print', 1, 38]],
    ['import', ['_H', 1, 32, 'x', 2, 'import', 1, 38]],
    ['an inherited name', ['_H', 1, 32, 'value', 1, 1, 2, '__proto__', 1, 38]],
    ['too many arguments', ['_H', 1, 29, 29, 2, 'lower', 2, 38]],
    ['a local below the stack', ['_H', 1, 36, 0, 38]],
    ['setting a local', ['_H', 1, 29, 29, 37, 0, 38]],
    ['a dict', ['_H', 1, 29, 29, 42, 1, 38]],
    ['stack underflow', ['_H', 1, 29, 11, 38]],
    ['return on an empty stack', ['_H', 1, 38]],
    ['and of nothing', ['_H', 1, 3, 0, 38]],
    ['unknown opcode', ['_H', 1, 999]],
    ['NaN', ['_H', 1, 34, NaN, 38]],
    ['infinity', ['_H', 1, 34, Infinity, 38]],
    ['a long string', ['_H', 1, 32, 'x'.repeat(1001), 38]],
    ['truncated operand', ['_H', 1, 32]],
    ['an empty program', ['_H', 1]],
    ['version 0', ['_h', 29, 38]],
    ['no version', ['_H', 32, 'input', 1, 1, 38]],
    ['an oversized program', ['_H', 1, ...Array(256).fill([29, 35]).flat(), 29, 38]],
    ['VM state', { bytecodes: { root: { bytecode: ['_H', 1, 29, 38] } }, stack: [], callStack: [], ip: 0 }],
    ['array-like object', { 0: '_H', 1: 1, 2: 29, 3: 38, length: 4 }],
    ['a string', '["_H", 1, 29, 38]'],
]

const ALLOWED_OPS = new Set([
    'JUMP_IF_STACK_NOT_NULL',
    'GET_GLOBAL',
    'CALL_GLOBAL',
    'AND',
    'OR',
    'NOT',
    'PLUS',
    'MINUS',
    'MULTIPLY',
    'DIVIDE',
    'MOD',
    'EQ',
    'NOT_EQ',
    'GT',
    'GT_EQ',
    'LT',
    'LT_EQ',
    'LIKE',
    'ILIKE',
    'NOT_LIKE',
    'NOT_ILIKE',
    'IN',
    'NOT_IN',
    'REGEX',
    'NOT_REGEX',
    'IREGEX',
    'NOT_IREGEX',
    'TRUE',
    'FALSE',
    'NULL',
    'STRING',
    'INTEGER',
    'FLOAT',
    'POP',
    'GET_LOCAL',
    'RETURN',
    'JUMP',
    'JUMP_IF_FALSE',
    'ARRAY',
    'TUPLE',
    'GET_PROPERTY',
    'GET_PROPERTY_NULLISH',
])
const ALLOWED_FUNCTIONS = new Set([
    'match',
    'like',
    'ilike',
    'position',
    'replaceAll',
    'splitByString',
    'startsWith',
    'length',
    'lower',
    'upper',
    'trim',
    'toString',
    'toInt',
    'toFloat',
    'round',
    'floor',
    'empty',
    'notEmpty',
    'isNull',
    'ifNull',
])
const FUZZ_TOKENS: unknown[] = [
    ...Array.from({ length: 60 }, (_, op) => op),
    -1,
    -16,
    0.5,
    100,
    2 ** 40,
    NaN,
    '',
    'x',
    'value',
    'input',
    'event',
    'constructor',
    '__proto__',
    'import',
    'print',
    'f',
    ...ALLOWED_FUNCTIONS,
    null,
    true,
    [],
    {},
]

function seededRandom(seed: number): () => number {
    return () => {
        seed = (seed + 0x6d2b79f5) | 0
        let t = Math.imul(seed ^ (seed >>> 15), 1 | seed)
        t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
        return ((t ^ (t >>> 14)) >>> 0) / 4294967296
    }
}

function rule(templateId: string, bytecode: unknown, input = '1'): ConditionalFormattingRule {
    return {
        id: 'rule',
        templateId,
        columnName: 'value',
        input,
        color: '#FFADAD',
        bytecode,
    } as ConditionalFormattingRule
}

function run(bytecode: unknown[], value: unknown, input: unknown): ReturnType<typeof execHog> {
    return execHog(bytecode, {
        globals: { value, input },
        functions: FORMATTING_FUNCTIONS,
        maxAsyncSteps: 0,
        timeout: 10_000,
        telemetry: true,
    })
}

function colors(rules: ConditionalFormattingRule[], value: unknown, columnType: ColumnScalar = 'INTEGER'): boolean {
    return conditionalFormattingColor(rules, execHog, 'value', columnType, value, false, false) !== undefined
}

const TEMPLATE_RESULTS_FOR_0_1_2_AGAINST_1: [string, boolean[]][] = [
    ['equals', [false, true, false]],
    ['not_equals', [true, false, true]],
    ['greater_than', [false, false, true]],
    ['greater_than_equal', [false, true, true]],
    ['less_than', [true, false, false]],
    ['less_than_equal', [true, true, false]],
    ['is_null', [false, false, false]],
    ['is_not_null', [true, true, true]],
]

describe('conditional formatting bytecode', () => {
    it.each(
        FORMATTING_TEMPLATES.flatMap((t) => [undefined, null, [], [...t.bytecode]].map((stored) => [t.id, stored]))
    )('colors cells as the %s template says when the rule stores %j', (templateId, stored) => {
        const expected = TEMPLATE_RESULTS_FOR_0_1_2_AGAINST_1.find(([id]) => id === templateId)?.[1]
        expect([0, 1, 2].map((value) => colors([rule(templateId as string, stored)], value))).toEqual(expected)
    })

    it.each(TEMPLATE_RESULTS_FOR_0_1_2_AGAINST_1)(
        'the %s template bytecode does what its Hog says for 0, 1 and 2 against 1',
        (templateId, expected) => {
            const template = FORMATTING_TEMPLATES.find((t) => t.id === templateId)
            expect([0, 1, 2].map((value) => run(template?.bytecode ?? [], value, 1).result)).toEqual(expected)
            if (templateId === 'is_null' || templateId === 'is_not_null') {
                expect(run(template?.bytecode ?? [], null, 1).result).toBe(templateId === 'is_null')
            }
        }
    )

    // Every case colors its cell, and a rule without a template colors nothing once refused, so a wrong refusal
    // shows up as a missing color.
    it.each(CUSTOM_PROGRAMS)('keeps the custom program %s working', (_name, bytecode, globals, expected) => {
        const columnType = typeof globals.input === 'number' ? 'INTEGER' : 'UNKNOWN'
        expect(colors([rule('not_a_template', bytecode, String(globals.input))], globals.value, columnType)).toBe(
            expected === true
        )
    })

    it.each([
        ['adds a little text', 'a'.repeat(100), 'x', true],
        ['would grow the text past the limit', 'a'.repeat(1000), 'x'.repeat(20), false],
        ['would grow it through an empty search', 'a', 'x'.repeat(6000), false],
    ])('colors a replaceAll rule only when it %s', (_name, value, input, colored) => {
        // return length(replaceAll(value, '', input)) > 0
        const bytecode = [
            '_H',
            1,
            33,
            0,
            32,
            'value',
            1,
            1,
            32,
            '',
            32,
            'input',
            1,
            1,
            2,
            'replaceAll',
            3,
            2,
            'length',
            1,
            13,
            38,
        ]
        const color = conditionalFormattingColor(
            [rule('equals', bytecode, input)],
            execHog,
            'value',
            'STRING',
            value,
            false,
            false
        )
        expect(color !== undefined).toBe(colored)
    })

    it('replaces text literally, without expanding $& into the match', () => {
        // return replaceAll(value, 'b', input) == 'a$&c'
        const bytecode = [
            '_H',
            1,
            32,
            'a$&c',
            32,
            'value',
            1,
            1,
            32,
            'b',
            32,
            'input',
            1,
            1,
            2,
            'replaceAll',
            3,
            11,
            38,
        ]
        const color = conditionalFormattingColor(
            [rule('equals', bytecode, '$&')],
            execHog,
            'value',
            'STRING',
            'abc',
            false,
            false
        )
        expect(color).toBeTruthy()
    })

    it.each(REJECTED_PROGRAMS)(
        'refuses %s, and falls back to the template when the rule names one',
        (_name, bytecode) => {
            expect([0, 1, 2].map((value) => colors([rule('not_a_template', bytecode)], value))).toEqual([
                false,
                false,
                false,
            ])
            // A program that ran would give the same colors under both templates, and these two disagree on every cell.
            expect([0, 1, 2].map((value) => colors([rule('equals', bytecode)], value))).toEqual([false, true, false])
            expect([0, 1, 2].map((value) => colors([rule('not_equals', bytecode)], value))).toEqual([true, false, true])
        }
    )

    it('keeps coloring other cells after a rule fails on one cell', () => {
        // return length(replaceAll(value, '', input)) > 0
        const bytecode = [
            '_H',
            1,
            33,
            0,
            32,
            'value',
            1,
            1,
            32,
            '',
            32,
            'input',
            1,
            1,
            2,
            'replaceAll',
            3,
            2,
            'length',
            1,
            13,
            38,
        ]
        const formattingRule = rule('equals', bytecode, 'x'.repeat(20))
        expect(colors([formattingRule], 'a'.repeat(1000), 'STRING')).toBe(false)
        expect(colors([formattingRule], 'a', 'STRING')).toBe(true)
    })

    it('never lets a random or mutated program run anything off the list', () => {
        const random = seededRandom(20261203)
        const pick = <T>(items: T[]): T => items[Math.floor(random() * items.length)]
        const seeds = CUSTOM_PROGRAMS.map(([, bytecode]) => bytecode)
        let accepted = 0
        for (let i = 0; i < 20_000; i++) {
            let program: unknown[]
            if (i % 2 === 0) {
                program = ['_H', 1, ...Array.from({ length: 1 + Math.floor(random() * 12) }, () => pick(FUZZ_TOKENS))]
            } else {
                program = [...pick(seeds)]
                for (let edits = 1 + Math.floor(random() * 3); edits > 0; edits--) {
                    const at = 2 + Math.floor(random() * (program.length - 1))
                    const kind = random()
                    if (kind < 0.5) {
                        program[at] = pick(FUZZ_TOKENS)
                    } else if (kind < 0.75) {
                        program.splice(at, 0, pick(FUZZ_TOKENS))
                    } else {
                        program.splice(at, 1)
                    }
                }
            }
            const rebuilt = rebuildFormattingBytecode(program)
            if (!rebuilt) {
                continue
            }
            accepted++
            expect(rebuilt).toEqual(program)
            const steps = (run(rebuilt, 'a,1', 'b').state?.telemetry ?? []).slice(1)
            expect(steps.length).toBeLessThanOrEqual(rebuilt.length)
            for (const [, chunk, , op, detail] of steps) {
                expect(['root', '']).toContain(chunk)
                expect(ALLOWED_OPS).toContain(op.split('/')[1])
                if (op.endsWith('/CALL_GLOBAL')) {
                    expect(ALLOWED_FUNCTIONS).toContain(detail)
                }
            }
        }
        expect(accepted).toBeGreaterThan(200)
    })

    it.each([
        ['a small pattern', 'a{3}', true],
        ['a pattern that expands past the size limit', '(a{100}){200}', false],
        ['empty groups inside repeats', '((()a){100}){100}', false],
        ['a character class past the size limit', '[' + 'b'.repeat(20_000) + 'a]', false],
    ])('runs a match rule with %s only when the pattern is within the limit', (_name, pattern, colored) => {
        // return match(value, input) or true, so the cell is colored whenever the pattern compiles
        const bytecode = ['_H', 1, 32, 'value', 1, 1, 32, 'input', 1, 1, 2, 'match', 2, 29, 4, 2, 38]
        expect(colors([rule('not_a_template', bytecode, pattern)], 'a', 'STRING')).toBe(colored)
    })

    it.each([
        // Each pattern is about 9,000 units, so the six together are past what one clear-all budget held.
        ['six large patterns', ['a', 'b', 'c', 'd', 'e', 'f'].map((atom) => `(?:${atom}{1000}){9}`), 6],
        ['patterns that differ only in repeated modifiers', ['(?i)x', '(?i)(?i)x', '(?i)(?i)(?i)x'], 1],
    ])('compiles %s once across a table of cells', (_name, patterns, compiles) => {
        // return match(value, input) or true
        const bytecode = ['_H', 1, 32, 'value', 1, 1, 32, 'input', 1, 1, 2, 'match', 2, 29, 4, 2, 38]
        const rules = patterns.map((pattern) => rule('not_a_template', bytecode, pattern))
        const compile = jest.spyOn(RE2JS, 'compile')
        try {
            for (let cell = 0; cell < 20; cell++) {
                for (const formattingRule of rules) {
                    colors([formattingRule], `cell ${cell}`, 'STRING')
                }
            }
            expect(compile).toHaveBeenCalledTimes(compiles)
        } finally {
            compile.mockRestore()
        }
    })

    it.each([
        // return length(value) == 5
        [
            'a VM marker',
            ['_H', 1, 33, 5, 32, 'value', 1, 1, 2, 'length', 1, 11, 38],
            '{"__hogCallable__": true, "length": 5}',
        ],
        // return replaceAll('a,b', value, 'x') == 'x'
        [
            'a __proto__ key',
            ['_H', 1, 32, 'x', 32, 'a,b', 32, 'value', 1, 1, 32, 'x', 2, 'replaceAll', 3, 11, 38],
            '{"__proto__": ["a", "b"]}',
        ],
    ])('treats an object cell with %s as plain data', (_name, bytecode, cell) => {
        expect(colors([rule('not_a_template', bytecode)], JSON.parse(cell), 'UNKNOWN')).toBe(false)
    })

    it('stops a rule whose text grows past the memory limit through a list', () => {
        const growText = Array.from({ length: 4 }, () => [32, 'X', 32, 'X' + 'b'.repeat(999), 2, 'replaceAll', 3])
        const copies = Array.from({ length: 30 }, () => [36, 0])
        const bytecode = [
            '_H',
            1,
            32,
            'X'.repeat(10) + 'a'.repeat(990),
            ...growText.flat(),
            ...copies.flat(),
            43,
            31,
            2,
            'toString',
            1,
            38,
        ]
        expect(colors([rule('not_a_template', bytecode)], 'a', 'STRING')).toBe(false)
    })

    it('stops a rule after three runs over the time budget, even when each run returns', () => {
        let now = 0
        const clock = jest.spyOn(performance, 'now').mockImplementation(() => (now += 10))
        try {
            const formattingRule = rule('not_a_template', ['_H', 1, 29, 38])
            expect([1, 2, 3, 4].map(() => colors([formattingRule], 'a', 'STRING'))).toEqual([true, true, true, false])
        } finally {
            clock.mockRestore()
        }
    })
})
