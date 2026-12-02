import { subscribe } from 'node:diagnostics_channel'
import { Counter } from 'prom-client'

import { logger } from './logger'

// Counts what --permission and --disallow-code-generation-from-strings would block, so a deployment can run with
// --permission-audit first and enforce once both counters stay at zero.

const PERMISSION_CHANNELS = ['fs', 'child', 'net', 'worker', 'addon', 'inspector', 'wasi', 'ffi']
const MAX_LOGGED_ACCESSES = 100

export const permissionModelAccessCounter = new Counter({
    name: 'nodejs_permission_model_access_total',
    help: 'Accesses that the Node permission model reported, by permission. Blocked when enforcing, logged in audit mode.',
    labelNames: ['permission'],
})

export const codeGenerationFromStringsCounter = new Counter({
    name: 'nodejs_code_generation_from_strings_total',
    help: 'Calls to Function constructors with source strings, by the package that made them.',
    labelNames: ['source'],
})

const loggedAccesses = new Set<string>()

function logFirstAccess(kind: string, detail: Record<string, unknown>): void {
    const key = `${kind}:${JSON.stringify(detail)}`
    if (loggedAccesses.has(key) || loggedAccesses.size >= MAX_LOGGED_ACCESSES) {
        return
    }
    loggedAccesses.add(key)
    logger.warn('🛡️', `runtime audit: ${kind}`, detail)
}

export function callerPackage(stack: string | undefined): string {
    const frame = stack
        ?.split('\n')
        .slice(1)
        .find((line) => !line.includes('runtime-audit'))
    const match = frame?.match(/.*node_modules\/((?:@[^/]+\/)?[^/]+)/)
    return match?.[1] ?? 'app'
}

function countCodeGeneration(): void {
    const source = callerPackage(new Error().stack)
    codeGenerationFromStringsCounter.inc({ source })
    logFirstAccess('code generation from strings', { source })
}

export function wrapFunctionConstructors(): void {
    const constructors = [
        Function,
        async function () {}.constructor,
        function* () {}.constructor,
        async function* () {}.constructor,
    ] as FunctionConstructor[]
    for (const original of constructors) {
        const counted = new Proxy(original, {
            apply(target, thisArg, args) {
                countCodeGeneration()
                return Reflect.apply(target, thisArg, args)
            },
            construct(target, args, newTarget) {
                countCodeGeneration()
                return Reflect.construct(target, args, newTarget)
            },
        })
        // defineProperty, not assignment: the async and generator constructors are read-only on their prototypes.
        Object.defineProperty(original.prototype, 'constructor', { value: counted })
        if (original === Function) {
            globalThis.Function = counted
        }
    }
}

for (const channel of PERMISSION_CHANNELS) {
    subscribe(`node:permission-model:${channel}`, (message) => {
        const { permission, resource } = message as { permission?: string; resource?: string }
        permissionModelAccessCounter.inc({ permission: permission ?? channel })
        logFirstAccess('permission model access', { permission, resource })
    })
}

const nodeFlags = [...process.execArgv, ...(process.env.NODE_OPTIONS ?? '').split(/\s+/)]
if (nodeFlags.some((flag) => flag === '--permission-audit' || flag === '--disallow-code-generation-from-strings')) {
    wrapFunctionConstructors()
}
