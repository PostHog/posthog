# CDP HogVM parity research

This note describes the CDP call sites at commit
[`a59afd57b0a1`](https://github.com/PostHog/posthog/commit/a59afd57b0a179a387b7ac074ea93e8f0b0d2365). The checks use repository fixtures and invented globals.

## Call sites

| Program | Stored bytecode and execution |
| --- | --- |
| Hog function filter | `filters.bytecode`. The caller skips empty filters and rejects irrelevant event names before it calls the VM. [Filter execution](../../../nodejs/src/cdp/utils/hog-function-filtering.ts#L419-L447) |
| Input template | For a Hog-templated input, the compiled value is in `inputs[key].bytecode`. `inputs_schema` describes inputs and helps select templating. `formatHogInput` finds bytecode leaves in nested arrays and objects. [Input rendering](../../../nodejs/src/cdp/services/hog-inputs.service.ts#L106-L158), [Bytecode traversal](../../../nodejs/src/cdp/services/hog-inputs.service.ts#L535-L595) |
| Mask | A function's `masking.bytecode` or a flow's `trigger_masking.bytecode` yields the value used for the masking key. [Mask execution](../../../nodejs/src/cdp/services/monitoring/hog-masker.service.ts#L119-L170) |
| Workflow filter or delay | Filters run on workflow filter globals. Delay expressions use `action.config.delay_until.bytecode` with the current variables and can run again when a job wakes. [Workflow filters](../../../nodejs/src/cdp/services/hogflows/hogflow-utils.ts#L100-L115), [Wait filters](../../../nodejs/src/cdp/services/hogflows/hogflow-utils.ts#L181-L230), [Delay expression](../../../nodejs/src/cdp/services/hogflows/actions/delay.ts#L112-L150) |
| Destination or workflow function body | A destination uses its stored `bytecode`. Workflow steps resolve the template's bytecode by `template_id`. The asynchronous executor provides the host function registry and resumes the program with results supplied by handlers. [Template resolution](../../../nodejs/src/cdp/services/hogflows/hogflow-functions.service.ts#L42-L79), [Async executor](../../../nodejs/src/cdp/services/hog-executor-async.service.ts#L240-L281) |
| Ingestion transformation | The Rust executor uses the Node binding and reports outcomes in `hogvm_rust_execution_total`. The shadow comparison was removed in [#70070](https://github.com/PostHog/posthog/pull/70070). The current counter measures executions and fallbacks. It has no value comparison. [Transformation executor](../../../nodejs/src/cdp/hog-transformations/rust-vm-executor.ts#L17-L42) |

## What the checks established

- The checked-in program corpus matched its saved reference output. The STL suite passed its gate with the allowlisted `toUnixTimestamp#0` difference in printed text. A live comparison of the same timestamp return through the binding and TypeScript returned the same JavaScript number. [Program harness](tests/parity.rs), [STL harness](tests/stl_parity.rs#L108-L129)
- The live VMs agreed on the sampled function and workflow filters, nested input lookup, masking lookup and delay value. The input bytecode came from the [checked-in destination fixture](../../../nodejs/src/cdp/_tests/stored-program/destination.json), and the workflow filter came from the [welcome email template](../../../products/workflows/backend/templates/welcome_email_sequence_template.json).
- In the checked-in destination body and an invented workflow template body, TypeScript suspended at `fetch` and resumed after a fake callback supplied a response. The Rust binding returned `Unknown function fetch`. The crate has resumable execution, while the Node binding supplies the synchronous transformation host functions. That host and suspend/resume contract is a prerequisite for comparing async bodies through the binding. [Rust crate interface](src/lib.rs#L33-L44), [Node binding execution](node/src/exec.rs#L138-L172), [TypeScript resume loop](../../../common/hogvm/typescript/src/execute.ts#L146-L178)
- `Unknown Global` can mean the runner omitted a root global. Run each case with the globals supplied by its CDP caller before counting it as a difference. `Not implemented` identifies a Rust operation or feature that rejected execution. Establish what TypeScript does with the same program before assigning a migration blocker. [Rust lookup and opcode handling](src/vm.rs#L260-L308), [Transformation error classification](../../../nodejs/src/cdp/hog-transformations/rust-vm.ts#L34-L47)

## Filter timing

The filter checks event name, an event property and a person property. It runs on constructed filter globals with alternating matching and nonmatching events. The globals carry the usual event, person, group, element and workflow fields, with two event property widths.

Run the timing from JavaScript around `exec`, `executeRegisteredSync` and `executeSync`. The registered handle is prepared before warm-up. Each timed call consumes the returned Boolean. This includes conversion into and out of the native binding and context setup. The Rust result's `durationUs` starts inside the binding after context and globals setup, so it measures a smaller span. The benchmark excludes event construction, prefiltering, logging, the CDP semaphore and queueing. [Filter globals](../../../nodejs/src/cdp/utils/hog-function-filtering.ts#L153-L180), [Rust timing boundary](node/src/exec.rs#L138-L172)

Run the fixture gates from the repository root:

```sh
.codex/with-flox cargo test --manifest-path rust/Cargo.toml -p hogvm --test parity -- --nocapture
.codex/with-flox cargo test --manifest-path rust/Cargo.toml -p hogvm --test stl_parity -- --nocapture
```

The fixture gates and the filter microbenchmark establish behavior for the programs exercised here. A runtime compatibility count requires executing the same stored programs with equivalent per-call-site globals, stubbing every async effect, and comparing status and return values. A stored-row inventory alone only establishes which code is present.

<details>
<summary>Filter benchmark script</summary>

Save as `/tmp/hogvm-parity-filter-bench.cjs` and run `.codex/with-flox node /tmp/hogvm-parity-filter-bench.cjs` from the repository root after building both VM packages.

```javascript
const assert = require('node:assert/strict')
const { performance } = require('node:perf_hooks')
const { resolve } = require('node:path')
const { exec, Operation: op } = require(resolve('common/hogvm/typescript/dist'))
const rust = require(process.env.HOGVM_ADDON_PATH ?? resolve('rust/common/hogvm/node'))

const read = (...path) => [...path.reverse().flatMap(key => [op.STRING, key]), op.GET_GLOBAL, path.length]
const equal = (path, expected) => [op.STRING, expected, ...read(...path), op.EQ]
const bytecode = [
    '_H', 1,
    ...equal(['event'], 'pageview'),
    ...equal(['properties', 'plan'], 'paid'),
    ...equal(['person', 'properties', 'country'], 'US'),
    op.AND, 3,
]
const globalsFor = (index, width) => ({
    event: index % 2 === 0 ? 'pageview' : 'pageleave',
    uuid: '00000000-0000-0000-0000-000000000001',
    timestamp: '2026-01-02T03:04:05Z',
    distinct_id: 'example-user',
    elements_chain: '',
    elements_chain_href: '',
    elements_chain_texts: [],
    elements_chain_ids: [],
    elements_chain_elements: [],
    properties: {
        plan: 'paid',
        ...Object.fromEntries(Array.from({ length: width }, (_, n) => ['field_' + n, 'fixture value ' + n])),
    },
    person: { id: 'example-person', properties: { country: 'US' } },
    pdi: { distinct_id: 'example-user', person_id: 'example-person', person: { id: 'example-person', properties: { country: 'US' } } },
    ...Object.fromEntries(Array.from({ length: 5 }, (_, n) => ['$group_' + n, null])),
    ...Object.fromEntries(Array.from({ length: 5 }, (_, n) => ['group_' + n, { properties: {} }])),
    variables: {},
})

const maxSteps = { maxSteps: 1_000_000 }
const handle = rust.registerProgram(bytecode)
const batchCalls = 30_000
const batches = 9
try {
    for (const width of [16, 100]) {
        const globals = Array.from({ length: 32 }, (_, index) => globalsFor(index, width))
        const variants = [
            ['typescript', value => exec(bytecode, { globals: value, maxAsyncSteps: 0 })],
            ['rustRegistered', value => rust.executeRegisteredSync(handle, value, maxSteps)],
            ['rustUnregistered', value => rust.executeSync(bytecode, value, maxSteps)],
        ]
        for (const [_name, evaluate] of variants) {
            for (const [index, value] of globals.entries()) {
                const result = evaluate(value)
                assert.equal(result.error, undefined)
                assert.equal(result.result, index % 2 === 0)
            }
            for (let index = 0; index < 12_000; index++) evaluate(globals[index % globals.length])
        }

        const timings = Object.fromEntries(variants.map(([name]) => [name, []]))
        for (let batch = 0; batch < batches; batch++) {
            for (let offset = 0; offset < variants.length; offset++) {
                const [name, evaluate] = variants[(batch + offset) % variants.length]
                let matches = 0
                const start = performance.now()
                for (let index = 0; index < batchCalls; index++) {
                    matches += Number(evaluate(globals[index % globals.length]).result)
                }
                timings[name].push((performance.now() - start) * 1000 / batchCalls)
                assert.equal(matches, batchCalls / 2)
            }
        }
        console.log(JSON.stringify({ width, microsecondsPerCall: timings }))
    }
} finally {
    rust.releaseProgram(handle)
}
```

</details>

<details>
<summary>Offline fixture probes</summary>

Save as `/tmp/hogvm-parity-probe.cjs` and run `.codex/with-flox node /tmp/hogvm-parity-probe.cjs` from the repository root.

```javascript
const assert = require('node:assert/strict')
const { resolve } = require('node:path')
const { exec, execAsync, Operation: op } = require(resolve('common/hogvm/typescript/dist'))
const rust = require(process.env.HOGVM_ADDON_PATH ?? resolve('rust/common/hogvm/node'))
const load = name => require(resolve('nodejs/src/cdp/_tests/stored-program', name + '.json')).stored
const savedDestination = load('destination').posthog_hogfunction
const savedWorkflow = load('workflow').posthog_hogflow
const savedFilter = require(resolve('products/workflows/backend/templates/welcome_email_sequence_template.json')).trigger.filters.bytecode
const code = (...tokens) => ['_H', 1, ...tokens]
const lookup = (...keys) => [...keys.reverse().flatMap(key => [op.STRING, key]), op.GET_GLOBAL, keys.length]
const call = (name, count) => [op.CALL_GLOBAL, name, count]
const globals = {
    event: { event: 'test_event', properties: { email: 'stored-program@example.com' } },
    person: { id: 'example', properties: { trial_end: '2026-01-15T00:00:00Z' } },
    inputs: { email: 'stored-program@example.com', url: 'https://example.com', data: { contacts: [] }, api_key: 'example-credential' },
}
const one = [
    ['function filter', code(op.STRING, 'test_event', ...lookup('event'), op.EQ), { event: 'test_event' }, true],
    ['input template', savedDestination.inputs.email.bytecode, globals, 'stored-program@example.com'],
    ['masking', code(...lookup('person', 'id')), globals, 'example'],
    ['workflow filter', savedFilter, { event: 'user signed up' }, true],
    ['workflow delay', code(...lookup('person', 'properties', 'trial_end')), globals, '2026-01-15T00:00:00Z'],
    ['timestamp return', code(op.STRING, '2021-01-01T12:34:56Z', ...call('toUnixTimestamp', 1)), globals, 1609504496],
]
for (const [label, bytecode, globalValues, expected] of one) {
    const ts = exec(bytecode, { globals: globalValues, maxAsyncSteps: 0 })
    const rs = rust.executeSync(bytecode, globalValues, { maxSteps: 1_000_000 })
    assert.equal(ts.finished, true, label)
    assert.equal(ts.result, expected, label)
    assert.equal(rs.error, undefined, label)
    assert.equal(rs.result, expected, label)
    console.log(label + ': equal')
}
async function checkAsync(label, bytecode) {
    const options = {
        globals,
        maxAsyncSteps: 5,
        asyncFunctions: { fetch: async () => ({ status: 200, body: {} }) },
    }
    const ts = exec(bytecode, options)
    assert.equal(ts.finished, false, label)
    assert.equal(ts.asyncFunctionName, 'fetch', label)
    assert.equal((await execAsync(bytecode, options)).finished, true, label)
    const rs = rust.executeSync(bytecode, globals, { maxSteps: 1_000_000 })
    assert.match(rs.error, /^Unknown function fetch$/, label)
    console.log(label + ': TS suspends and resumes with fake callback; Rust Unknown function fetch')
}
async function main() {
    assert.ok(savedWorkflow.actions.some(action => action.type === 'function'))
    await checkAsync('stored destination body fixture', savedDestination.bytecode)
    await checkAsync('workflow template body', code(...lookup('inputs', 'url'), ...call('fetch', 1)))
}
main().catch(error => {
    console.error(error)
    process.exitCode = 1
})
```

</details>
