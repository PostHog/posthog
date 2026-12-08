const assert = require('node:assert/strict')
const { execFileSync } = require('node:child_process')
const { createRequire } = require('node:module')
const { join } = require('node:path')
const { test } = require('node:test')

const requireHogvm = createRequire(join(__dirname, '../../../../common/hogvm/typescript/package.json'))
requireHogvm('@swc-node/register')
const { exec } = requireHogvm('./src/execute')
const { convertHogToJS } = requireHogvm('./src/utils')
const callGlobal = 2
const getProperty = 45
const returnValue = 38
const string = 32
const { closures, stl, tuple } = require('./static/resume_research_programs.json')

const rustDriver = join(process.env.CARGO_TARGET_DIR, 'debug/examples/resume_research')
const asyncFetch = 'asyncFetch'
const roundTrip = (value) => JSON.parse(JSON.stringify(value))
const nodeOptions = (name) => ({
    asyncFunctions: { [name]: async () => null },
    maxAsyncSteps: 8,
    telemetry: true,
    timeout: 10_000,
})
const nodeStart = (bytecode, name = asyncFetch) => exec(bytecode, nodeOptions(name))
const nodeResume = (state, value, name = asyncFetch) => {
    const restored = roundTrip(state)
    restored.stack.push(value)
    return exec(restored, nodeOptions(name))
}
const rustStep = (bytecode, asyncFunction, state, value) =>
    JSON.parse(
        execFileSync(rustDriver, [], {
            input: JSON.stringify({ bytecode, asyncFunction, state, value }),
            encoding: 'utf8',
        })
    )
const resultProgram = (name) => ['_H', 1, callGlobal, name, 0, returnValue]
const keysProgram = (name) => ['_H', 1, callGlobal, name, 0, callGlobal, 'keys', 1, returnValue]
const propertyProgram = (name, property) => ['_H', 1, callGlobal, name, 0, string, property, getProperty, returnValue]

const httpHandlers = [
    'fetch',
    'postHogAddToStaticCohort',
    'postHogClassify',
    'postHogCreateAccount',
    'postHogCreateCustomerTask',
    'postHogCreateTask',
    'postHogGetAccount',
    'postHogGetTicket',
    'postHogOptOutOfMessages',
    'postHogReplayVisionScan',
    'postHogRunScout',
    'postHogSendTicketMessage',
    'postHogSetAccountProperties',
    'postHogSlackDmTeamMember',
    'postHogUpdateAccount',
    'postHogUpdateTicket',
]
const handlerReturns = [
    ...httpHandlers.map((name) => [
        name,
        [{ status: 200, body: { result: [1, true, null] } }, { status: 503, body: 'try again' }, { status: 204 }],
    ]),
    ['sendEmail', [{ success: true }, { success: false }]],
    [
        'sendPushNotification',
        [
            { success: true, error: null },
            { success: false, error: 'not delivered' },
        ],
    ],
    ['produceToWarehouseWebhooks', [null]],
]

for (const [name, values] of handlerReturns) {
    test(`${name} passes representative JSON returns in both directions`, () => {
        const bytecode = resultProgram(name)
        const node = nodeStart(bytecode, name)
        const rust = rustStep(bytecode, name)
        assert.equal(node.asyncFunctionName, name)
        assert.equal(rust.function, name)
        for (const value of values) {
            const ready = roundTrip({ ...node.state, stack: [...node.state.stack, value] })
            const handlerResult = ready.stack.pop()
            assert.deepEqual(rustStep(bytecode, name, ready, handlerResult), { value })

            const resumed = nodeResume(rust.state, value, name)
            assert.equal(resumed.finished, true)
            assert.deepEqual(convertHogToJS(resumed.result), value)
        }
    })
}

test('closed and open upvalues and an active catch survive alternating VM hops', () => {
    const nodeFirst = nodeStart(closures).state
    const rustFirst = rustStep(closures, asyncFetch).state
    for (const state of [nodeFirst, rustFirst]) {
        assert.equal(state.callStack.length, 2)
        assert.equal(state.throwStack.length, 1)
        assert.ok(state.upvalues.some((cell) => cell.closed))
        assert.ok(state.upvalues.some((cell) => !cell.closed))
        assert.equal(state.asyncSteps, 1)
        assert.ok(state.maxMemUsed > 0)
        assert.ok(state.ops > 0)
    }

    const rust = rustStep(closures, asyncFetch, nodeFirst, -1)
    const node = nodeResume(rustFirst, -1)
    assert.equal(rust.function, asyncFetch, JSON.stringify(rust))
    assert.equal(node.asyncFunctionName, asyncFetch)
    assert.deepEqual(rust.args, [2])
    assert.deepEqual(node.asyncFunctionArgs, [2])
    for (const [prior, next] of [
        [nodeFirst, rust.state],
        [rustFirst, node.state],
    ]) {
        assert.equal(next.asyncSteps, 2)
        assert.ok(next.maxMemUsed >= prior.maxMemUsed)
        assert.ok(next.ops > prior.ops)
    }
    assert.equal(nodeResume(rust.state, 27).result, 42)
    assert.deepEqual(rustStep(closures, asyncFetch, node.state, 27), { value: 42 })
})

test('Node resets trace collection after resume while Rust keeps the trace prefix', () => {
    const nodeFirst = { ...nodeStart(closures).state, syncDuration: 25 }
    const rustFirst = rustStep(closures, asyncFetch).state
    const rust = rustStep(closures, asyncFetch, nodeFirst, -1).state
    const node = nodeResume(rustFirst, -1).state
    assert.deepEqual(rust.telemetry.slice(0, nodeFirst.telemetry.length), nodeFirst.telemetry)
    assert.equal(node.telemetry[0][3], 'START')
    assert.equal(rust.syncDuration, 0)
    assert.ok(nodeResume(nodeFirst, -1).state.syncDuration >= 25)
})

test('the builtin arrayMap module frame returns through both VMs', () => {
    const nodeFirst = nodeStart(stl).state
    const rustFirst = rustStep(stl, asyncFetch).state
    for (const state of [nodeFirst, rustFirst]) {
        assert.ok(state.callStack.some((frame) => frame.chunk === 'stl/arrayMap'))
    }
    const rust = rustStep(stl, asyncFetch, nodeFirst, 10)
    const node = nodeResume(rustFirst, 10)
    assert.deepEqual(rust.args, [2])
    assert.deepEqual(node.asyncFunctionArgs, [2])
    assert.deepEqual(nodeResume(rust.state, 20).result, [10, 20])
    assert.deepEqual(rustStep(stl, asyncFetch, node.state, 20), { value: [10, 20] })
})

test('Node accepts the legacy bytecode field while the Rust snapshot decoder requires bytecodes', () => {
    const bytecode = resultProgram(asyncFetch)
    const { bytecodes, ...state } = nodeStart(bytecode).state
    const legacyState = { ...state, bytecode: bytecodes.root.bytecode }
    assert.equal(nodeResume(legacyState, 42).result, 42)
    assert.match(rustStep(bytecode, asyncFetch, legacyState, 42).snapshotError, /missing field `bytecodes`/)
})

test('Rust sorts JSON object keys in the async return while Node retains insertion order', () => {
    const bytecode = [
        '_H',
        1,
        callGlobal,
        asyncFetch,
        0,
        string,
        'body',
        getProperty,
        callGlobal,
        'keys',
        1,
        returnValue,
    ]
    const state = nodeStart(bytecode).state
    const response = { status: 200, body: { z: 1, a: 2 } }
    assert.deepEqual(nodeResume(state, response).result, ['z', 'a'])
    assert.deepEqual(rustStep(bytecode, asyncFetch, state, response), { value: ['a', 'z'] })
})

test('a queued response loses its undefined property on JSON serialization', () => {
    const name = 'fetch'
    const bytecode = keysProgram(name)
    const state = nodeStart(bytecode, name).state
    const emptyBody = { status: 204, body: undefined }
    assert.deepEqual(nodeResume(state, emptyBody, name).result, ['status', 'body'])
    assert.deepEqual(nodeResume(state, roundTrip(emptyBody), name).result, ['status'])
    assert.deepEqual(rustStep(bytecode, name, state, emptyBody), { value: ['status'] })
    const bodyBytecode = propertyProgram(name, 'body')
    const bodyState = nodeStart(bodyBytecode, name).state
    assert.equal(nodeResume(bodyState, emptyBody, name).result, null)
    assert.deepEqual(rustStep(bodyBytecode, name, bodyState, emptyBody), { value: null })
})

test('a tuple held across suspension uses different wire representations', () => {
    const nodeState = nodeStart(tuple).state
    const rustState = rustStep(tuple, asyncFetch).state
    assert.deepEqual(nodeState.stack, [[1, 2]])
    assert.deepEqual(rustState.stack, [{ __hogTuple__: true, items: [1, 2] }])
    assert.deepEqual(rustStep(tuple, asyncFetch, nodeState, null), { value: [1, 2] })
    assert.deepEqual(convertHogToJS(nodeResume(rustState, null).result), { __hogTuple__: true, items: [1, 2] })
})
