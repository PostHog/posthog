import { HOG_FILTERS_EXAMPLES } from '../_tests/examples'
import { createHogExecutionGlobals } from '../_tests/fixtures'
import { RustFilterTrace, requireHogvmNodeModule } from '../hog-transformations/rust-vm'
import { NodeTrace, findDivergence, traceOnNode } from './filter-rust-divergence'
import { convertToHogFunctionFilterGlobal } from './hog-function-filtering'

// Generous, so a slow runner cannot cut a trace short. The production deadline is the default.
const TEST_TRACE_TIMEOUT_MS = 10_000

describe('filter-rust-divergence', () => {
    const addon = requireHogvmNodeModule()!
    const globals = convertToHogFunctionFilterGlobal(
        createHogExecutionGlobals({
            event: {
                uuid: 'uuid',
                event: '$autocapture',
                elements_chain: 'a.btn:href="/reload"text="Reload the page"attr_id="cta"',
                distinct_id: 'distinct_id',
                url: 'http://localhost:8000/events/1',
                properties: { $current_url: 'https://example.com/private-path', $browser: 'Chrome' },
                timestamp: '2025-01-01T00:00:00.000Z',
            },
        })
    )

    const traceBoth = (bytecode: unknown[], filterGlobals = globals) => {
        const handle = addon.registerProgram!(bytecode)
        try {
            const node = traceOnNode(bytecode, filterGlobals, TEST_TRACE_TIMEOUT_MS)
            const rust = addon.traceFilter!(handle, filterGlobals, { timeoutMs: TEST_TRACE_TIMEOUT_MS })
            return { node, rust, divergence: findDivergence(node, rust) }
        } finally {
            addon.releaseProgram!(handle)
        }
    }

    // These fail on the Node VM too, which then returns no trace to compare.
    const agreeing: [string, unknown[]][] = Object.entries(HOG_FILTERS_EXAMPLES)
        .filter(
            ([name, { filters }]) =>
                Array.isArray(filters?.bytecode) &&
                filters.bytecode[0] === '_H' &&
                !name.startsWith('broken_filters') &&
                !['filters_never_finish', 'filters_bad_event_json'].includes(name)
        )
        .map(([name, { filters }]) => [name, filters!.bytecode!])
    agreeing.push([
        '2 * 3 == 6, whose opcode 8 is MULT in Rust and MULTIPLY in Node',
        ['_H', 1, 33, 2, 33, 3, 8, 33, 6, 11, 38],
    ])

    it.each(agreeing)('both VMs trace %s instruction for instruction', (_name, bytecode) => {
        const { node, rust, divergence } = traceBoth(bytecode)

        expect(rust.stop).toBe('finished')
        expect(node.stop).toBe('finished')
        expect(node.steps.length).toBeGreaterThan(0)
        expect(divergence.commonSteps).toBe(node.steps.length)
        expect(divergence.commonSteps).toBe(rust.steps.length)
    })

    it('points at the STL call the Rust VM failed on, with its operand types', () => {
        const { divergence } = traceBoth(HOG_FILTERS_EXAMPLES.filters_bad_event_json.filters!.bytecode!)

        expect(divergence).toMatchObject({
            at: 'jsonParse',
            op: '2/CALL_GLOBAL',
            node: { resultType: 'Null' },
            rust: { operands: ['Null'] },
        })
    })

    it('keeps out of both traces an email the filter reads before Rust fails on jsonParse', () => {
        const bytecode = ['_H', 1, 32, 'email', 32, 'properties', 1, 2, 32, 'missing', 32, 'properties', 1, 2]
        const withEmail = convertToHogFunctionFilterGlobal(
            createHogExecutionGlobals({
                event: {
                    uuid: 'uuid',
                    event: '$pageview',
                    elements_chain: '',
                    distinct_id: 'distinct_id',
                    url: 'http://localhost:8000/events/1',
                    properties: { email: 'someone@example.com' },
                    timestamp: '2025-01-01T00:00:00.000Z',
                },
            })
        )

        const traced = traceBoth([...bytecode, 2, 'jsonParse', 1, 2, 'concat', 2, 38], withEmail)

        expect(traced.divergence).toMatchObject({ at: 'jsonParse', node: { resultType: 'String(19)' } })
        expect(traced.rust.steps.map((step) => step.produced)).toContain('String(19)')
        expect(JSON.stringify(traced)).not.toContain('someone@example.com')
    })

    it('says when the Node replay ran out of time', () => {
        const node = traceOnNode(['_H', 1, 39, -2], globals, 5)

        expect(node.stop).toBe('timeout')
        expect(node.steps.length).toBeGreaterThan(0)
    })

    it('says the Node replay ran out of time when its last call finished past the timeout', () => {
        let nowMs = 0
        jest.spyOn(performance, 'now').mockImplementation(() => nowMs)
        const callsLength = ['_H', 1, 32, 'abc', 2, 'length', 1, 38]
        const replay = (tookMs: number) => {
            nowMs = 0
            const vmStartedAt = Date.now()
            const advanceAsTheVmStarts = () => {
                nowMs = tookMs
                return vmStartedAt
            }
            jest.spyOn(Date, 'now').mockImplementationOnce(advanceAsTheVmStarts)
            return traceOnNode(callsLength, globals, 5).stop
        }
        try {
            expect([replay(4.9), replay(5.1)]).toEqual(['finished', 'timeout'])
        } finally {
            jest.restoreAllMocks()
        }
    })

    it.each([
        ['a short result', 'a😀b', { stop: 'finished', resultType: 'String(3)' }],
        ['a long result past the deadline', 'a'.repeat(100_000), { stop: 'timeout' }],
    ])('describes %s only within the deadline', (_name, returned, expected) => {
        let nowMs = 0
        jest.spyOn(performance, 'now').mockImplementation(() => nowMs++)
        try {
            expect(traceOnNode(['_H', 1, 32, returned, 38], globals, 5)).toMatchObject(expected)
        } finally {
            jest.restoreAllMocks()
        }
    })

    it('starts the Rust trace deadline before it converts the globals', () => {
        const handle = addon.registerProgram!(['_H', 1, 29, 38])
        const slowGlobals = {
            ...globals,
            get slow() {
                const until = performance.now() + 5
                while (performance.now() < until) {
                    continue
                }
                return 1
            },
        }
        try {
            expect(addon.traceFilter!(handle, slowGlobals, { timeoutMs: 1 })).toEqual({ stop: 'timeout', steps: [] })
        } finally {
            addon.releaseProgram!(handle)
        }
    })

    const nameEqualsOps = ['32/STRING', '32/STRING', '1/GET_GLOBAL', '11/EQ', '38/RETURN']
    const nodeTrace = (length: number, stop: NodeTrace['stop'] = 'finished'): NodeTrace => ({
        steps: nameEqualsOps.slice(0, length).map((op, i) => ({ chunk: 'root', ip: 2 * i + 2, op })),
        stop,
        resultType: stop === 'finished' ? 'Boolean' : undefined,
    })
    const rustTrace = (length: number, stop: RustFilterTrace['stop']): RustFilterTrace => ({
        steps: nameEqualsOps.slice(0, length).map((op, i) => ({ chunk: 'root', ip: 2 * i + 2, op, operands: [] })),
        stop,
    })

    it.each<[string, NodeTrace, RustFilterTrace, { at: string; op?: string }]>([
        [
            'both VMs run the same path to different results',
            nodeTrace(5),
            rustTrace(5, 'finished'),
            {
                at: 'same_path',
                op: '11/EQ',
            },
        ],
        ['Rust fails on the last instruction both VMs ran', nodeTrace(5), rustTrace(5, 'error'), { at: 'RETURN' }],
        [
            'the Node replay ran out of time first',
            nodeTrace(3, 'timeout'),
            rustTrace(5, 'finished'),
            {
                at: 'trace_timeout',
            },
        ],
        ['the Node replay failed first', nodeTrace(3, 'error'), rustTrace(5, 'finished'), { at: 'node_trace_failed' }],
        [
            'the Rust trace ran out of time before its first step',
            nodeTrace(5),
            rustTrace(0, 'timeout'),
            { at: 'trace_incomplete' },
        ],
        [
            'the Rust trace hit its step cap first',
            nodeTrace(5),
            rustTrace(3, 'trace_limit'),
            {
                at: 'trace_incomplete',
            },
        ],
    ])('labels a divergence where %s', (_case, node, rust, expected) => {
        expect(findDivergence(node, rust)).toMatchObject(expected)
    })
})
