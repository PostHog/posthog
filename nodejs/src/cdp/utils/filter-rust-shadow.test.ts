import { HogVMException } from '@posthog/hogvm'

import { currentRuntimeContractHash } from './filter-runtime'
import { FilterShadowEntry, compareFilterOutcomes, loggableRustError } from './filter-rust-shadow'

describe('compareFilterOutcomes', () => {
    it.each<[string, FilterShadowEntry['node'], { result?: unknown; error?: string }, string]>([
        ['both match', { match: true }, { result: true }, 'agree/none'],
        ['a non-boolean result is a non-match on both', { match: false }, { result: 'yes' }, 'agree/none'],
        ['the results differ', { match: true }, { result: false }, 'mismatch/none'],
        ['Rust errors where Node answered', { match: false }, { error: 'Division by zero' }, 'rust_error/data'],
        ['Rust lacks a function', { match: false }, { error: 'Unknown function foo' }, 'rust_unsupported/legacy'],
        [
            'Rust refuses the legacy header',
            { match: true },
            { error: 'invalid program: Invalid bytecode: Invalid bytecode marker: String("_h")' },
            'rust_unsupported/legacy',
        ],
        ['Node errored', { error: new HogVMException('bad', 'data') }, { result: true }, 'excluded/none'],
        ['Node ran out of time', { error: new HogVMException('slow', 'limit') }, { error: 'slow' }, 'excluded/none'],
    ])('%s', (_case, node, rust, expected) => {
        const { outcome, errorClass, budget } = compareFilterOutcomes({ node }, { durationUs: 1, ...rust })

        expect(`${outcome}/${errorClass}`).toBe(expected)
        expect(budget).toBeUndefined()
    })

    it.each([
        ['Execution timed out after 5 seconds. Performed 100 ops.', 'deadline'],
        ['Memory limit of 67108864 bytes exceeded. Tried to allocate 67108900 bytes.', 'memory'],
        ['Out of resource: Heap Memory', 'memory'],
    ])('counts "%s" as a %s budget hit', (error, budget) => {
        expect(compareFilterOutcomes({ node: { match: true } }, { durationUs: 1, error })).toEqual({
            outcome: 'rust_error',
            errorClass: 'limit',
            budget,
        })
    })

    it('classifies a Rust contract error against the bytecode stamp like the Node VM does', () => {
        const rust = { durationUs: 1, error: 'Unknown Global foo' }
        const classOf = (bytecodeContract?: string) =>
            compareFilterOutcomes({ node: { match: false }, bytecodeContract }, rust).errorClass

        expect([classOf(undefined), classOf('older'), classOf(currentRuntimeContractHash())]).toEqual([
            'legacy',
            'drift',
            'bug',
        ])
    })
})

describe('loggableRustError', () => {
    it.each([
        ['Invalid number someone@example.com', 'Invalid number'],
        ['Uncaught exception: Error: token abc123 rejected', 'Uncaught exception'],
        ['Native call failed: unknown timezone Europe/Secret', 'Native call failed'],
        ['Invalid value of type Null, expected String', 'Invalid value of type Null, expected String'],
        ['Invalid value of type Null, expected String and more', 'other'],
        ['a message nobody planned for', 'other'],
    ])('logs %j as %j', (error, logged) => {
        expect(loggableRustError(error)).toBe(logged)
    })
})
