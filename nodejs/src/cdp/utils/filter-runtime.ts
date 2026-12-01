import { createHash } from 'crypto'

import { ASYNC_STL, BYTECODE_STL, STL } from '@posthog/hogvm'

import { ClickHouseTimestamp, ProjectId, RawClickHouseEvent } from '../../types'
import { HogFunctionInvocationGlobals, HogFunctionInvocationGlobalsWithInputs } from '../types'
import { convertClickhouseRawEventToFilterGlobals, convertToHogFunctionFilterGlobal } from './hog-function-filtering'

export const FILTER_GLOBALS_RELATIVE_PATH = 'products/cdp/backend/filter_globals.json'

export type FilterRuntime = {
    roots: string[]
    callables: string[]
    functions: Record<string, [number, number | null]>
    template_roots: string[]
}

const templateRoots: Record<keyof HogFunctionInvocationGlobalsWithInputs, true> = {
    project: true,
    source: true,
    event: true,
    person: true,
    groups: true,
    request: true,
    unsubscribe_url: true,
    unsubscribe_url_one_click: true,
    actions: true,
    variables: true,
    inputs: true,
}

const invocationGlobals: Pick<HogFunctionInvocationGlobals, 'event' | 'person' | 'groups' | 'variables'> = {
    event: {
        uuid: '00000000-0000-0000-0000-000000000001',
        event: '$pageview',
        distinct_id: 'distinct-id',
        elements_chain: 'a:href="https://example.com"',
        properties: { $current_url: 'https://example.com' },
        timestamp: '2026-01-01T00:00:00.000Z',
        url: 'https://example.com/events/1',
    },
    person: {
        id: '00000000-0000-0000-0000-000000000002',
        name: 'example',
        url: 'https://example.com/persons/1',
        properties: { email: 'person@example.com' },
    },
    groups: {
        organization: { id: 'org-1', type: 'organization', index: 0, url: '', properties: { plan: 'pro' } },
    },
    variables: { threshold: 10 },
}

const rawEvent: RawClickHouseEvent = {
    uuid: '00000000-0000-0000-0000-000000000001',
    event: '$pageview',
    team_id: 1,
    project_id: 1 as ProjectId,
    distinct_id: 'distinct-id',
    timestamp: '2026-01-01 00:00:00.000000' as ClickHouseTimestamp,
    created_at: '2026-01-01 00:00:00.000000' as ClickHouseTimestamp,
    properties: JSON.stringify({ $current_url: 'https://example.com' }),
    elements_chain: 'a:href="https://example.com"',
    person_id: '00000000-0000-0000-0000-000000000002',
    person_properties: JSON.stringify({ email: 'person@example.com' }),
    group0_properties: JSON.stringify({ plan: 'pro' }),
    person_mode: 'full',
    historical_migration: false,
}

const MIN_ROOTS = 20
const MIN_CALLABLES = 100

export function describeFilterRuntime(): FilterRuntime {
    const fromInvocation = Object.keys(convertToHogFunctionFilterGlobal(invocationGlobals)).sort()
    const fromRawEvent = Object.keys(convertClickhouseRawEventToFilterGlobals(rawEvent)).sort()
    if (JSON.stringify(fromInvocation) !== JSON.stringify(fromRawEvent)) {
        throw new Error(
            `The two filter-globals builders disagree.\n  invocation: ${fromInvocation.join(', ')}\n  raw event:  ${fromRawEvent.join(', ')}`
        )
    }

    const offered = (name: string): boolean => !Object.hasOwn(ASYNC_STL, name) && name !== 'print'
    const callables = Object.keys(STL).filter(offered).sort()
    const functions: Record<string, [number, number | null]> = {}
    for (const name of Object.keys(STL).filter(offered).sort()) {
        functions[name] = [STL[name].minArgs ?? 0, STL[name].maxArgs ?? null]
    }
    for (const name of Object.keys(BYTECODE_STL).filter(offered).sort()) {
        functions[name] ??= [BYTECODE_STL[name][0].length, BYTECODE_STL[name][0].length]
    }

    if (fromInvocation.length < MIN_ROOTS || Object.keys(functions).length < MIN_CALLABLES) {
        throw new Error(
            `Suspiciously small runtime description: ${fromInvocation.length} roots, ${callables.length} callables`
        )
    }
    return { roots: fromInvocation, callables, functions, template_roots: Object.keys(templateRoots).sort() }
}

export function runtimeContractHash(runtime: FilterRuntime = describeFilterRuntime()): string {
    const canonical = JSON.stringify({
        roots: runtime.roots,
        callables: runtime.callables,
        functions: Object.fromEntries(Object.entries(runtime.functions).sort(([a], [b]) => a.localeCompare(b))),
        template_roots: runtime.template_roots,
    })
    return createHash('sha256').update(canonical).digest('hex').slice(0, 16)
}

let cachedRuntimeContractHash: string | undefined

export function currentRuntimeContractHash(): string {
    cachedRuntimeContractHash ??= runtimeContractHash()
    return cachedRuntimeContractHash
}

export function renderFilterGlobalsFile(runtime: FilterRuntime): string {
    return (
        JSON.stringify(
            {
                $comment:
                    'Generated. Do not edit: run `pnpm --filter=@posthog/nodejs run build:filter-globals`. ' +
                    'roots are the data globals the CDP filter runtime builds for a hog function. callables are ' +
                    'the standard-library names the VM hands back as values and can then invoke, so they are the ' +
                    'ones a filter can pass as a callback. functions are every standard-library name a filter can ' +
                    'call directly, with the argument count the VM enforces as [min, max]. template_roots are the ' +
                    'names an input template can read. Django reads this to refuse a filter or an input the ' +
                    'runtime could not evaluate. contract is a hash of the rest, stamped on compiled bytecode.',
                contract: runtimeContractHash(runtime),
                roots: runtime.roots,
                callables: runtime.callables,
                functions: runtime.functions,
                template_roots: runtime.template_roots,
            },
            null,
            4
        ) + '\n'
    )
}
