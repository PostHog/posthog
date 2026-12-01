import { DateTime } from 'luxon'
import { Counter, Histogram } from 'prom-client'

import { ExecResult } from '@posthog/hogvm'

import { HogFlow } from '~/cdp/schema/hogflow'
import { parseJSON } from '~/common/utils/json-parse'
import { logger } from '~/common/utils/logger'
import { createTrackedRE2 } from '~/common/utils/tracked-re2'
import { UUIDT, clickHouseTimestampToISO } from '~/common/utils/utils'

import { RawClickHouseEvent } from '../../types'
import {
    HogFunctionFilterGlobals,
    HogFunctionInvocationGlobals,
    HogFunctionType,
    LogEntry,
    MinimalAppMetric,
} from '../types'
import { currentRuntimeContractHash } from './filter-runtime'
import { HogErrorClass, classifyHogError } from './hog-error-classification'
import { execHog } from './hog-exec'

const HREF_REGEX = createTrackedRE2(/(?::|")href="(.*?)"/, undefined, 'hog-filtering:href')
const TEXT_REGEX = createTrackedRE2(/(?::|")text="(.*?)"/g, undefined, 'hog-filtering:text')
const ID_REGEX = createTrackedRE2(/(?::|")attr_id="(.*?)"/g, undefined, 'hog-filtering:id')
const ELEMENT_REGEX = createTrackedRE2(
    /(?:^|;)(a|button|form|input|select|textarea|label)(?:\.|$|:)/g,
    undefined,
    'hog-filtering:element'
)

const hogFunctionFilterDuration = new Histogram({
    name: 'cdp_hog_function_filter_duration_ms',
    help: 'Processing time for filtering a function',
    buckets: [0, 10, 20, 50, 100, 200, 300, 500, 1000],
    labelNames: ['type'],
})

const hogFunctionFilterOutcomes = new Counter({
    name: 'cdp_hog_function_filter_outcome',
    help: 'Count of filter outcomes',
    labelNames: ['result', 'result_type'],
})

const hogFunctionFilterErrors = new Counter({
    name: 'cdp_hog_function_filter_error',
    help: 'A filter threw while being evaluated, by the code path that asked for it',
    labelNames: ['caller', 'type', 'reason', 'class'],
})

type FilterErrorReason = 'not_compiled' | 'no_bytecode' | 'prefilter' | 'vm_error' | 'unknown'

const hogFunctionPreFilterCounter = new Counter({
    name: 'cdp_hog_function_prefilter_result',
    help: 'Count of pre-filter results',
    labelNames: ['result'],
})

interface HogFilterResult {
    match: boolean
    error?: unknown
    errorClass?: HogErrorClass
    logs: LogEntry[]
    metrics: MinimalAppMetric[]
}

function getElementsChainHref(elementsChain: string): string {
    const hrefMatch = HREF_REGEX.exec(elementsChain)
    return hrefMatch ? hrefMatch[1] : ''
}

function getElementsChainTexts(elementsChain: string): string[] {
    const textMatches = new Set<string>()
    TEXT_REGEX.lastIndex = 0
    let textMatch
    while ((textMatch = TEXT_REGEX.exec(elementsChain)) !== null) {
        textMatches.add(textMatch[1])
    }
    return Array.from(textMatches)
}

function getElementsChainIds(elementsChain: string): string[] {
    const idMatches = new Set<string>()
    ID_REGEX.lastIndex = 0
    let idMatch
    while ((idMatch = ID_REGEX.exec(elementsChain)) !== null) {
        idMatches.add(idMatch[1])
    }
    return Array.from(idMatches)
}

function getElementsChainElements(elementsChain: string): string[] {
    const elementMatches = new Set<string>()
    ELEMENT_REGEX.lastIndex = 0
    let elementMatch
    while ((elementMatch = ELEMENT_REGEX.exec(elementsChain)) !== null) {
        elementMatches.add(elementMatch[1])
    }
    return Array.from(elementMatches)
}

export function convertClickhouseRawEventToFilterGlobals(event: RawClickHouseEvent): HogFunctionFilterGlobals {
    const properties = event.properties ? parseJSON(event.properties) : {}
    const elementsChain = event.elements_chain ?? properties['$elements_chain']

    const eventTimestamp = DateTime.fromISO(event.timestamp).isValid
        ? event.timestamp
        : clickHouseTimestampToISO(event.timestamp)

    let person: HogFunctionFilterGlobals['person'] = null
    let pdi: HogFunctionFilterGlobals['pdi'] = null

    if (event.person_id) {
        const personProperties = event.person_properties ? parseJSON(event.person_properties) : {}

        person = {
            id: event.person_id,
            properties: personProperties,
        }

        pdi = {
            distinct_id: event.distinct_id,
            person_id: event.person_id,
            person: {
                id: event.person_id,
                properties: personProperties,
            },
        }
    }

    const response: HogFunctionFilterGlobals = {
        event: event.event,
        uuid: event.uuid,
        elements_chain: elementsChain,
        elements_chain_href: '',
        elements_chain_texts: [] as string[],
        elements_chain_ids: [] as string[],
        elements_chain_elements: [] as string[],
        timestamp: eventTimestamp,
        properties,
        person,
        pdi,
        distinct_id: event.distinct_id,
        $group_0: null,
        $group_1: null,
        $group_2: null,
        $group_3: null,
        $group_4: null,
        group_0: { properties: {} },
        group_1: { properties: {} },
        group_2: { properties: {} },
        group_3: { properties: {} },
        group_4: { properties: {} },
        variables: {},
    }

    const groupProperties = [
        event.group0_properties,
        event.group1_properties,
        event.group2_properties,
        event.group3_properties,
        event.group4_properties,
    ]

    groupProperties.forEach((groupPropsString, index) => {
        if (groupPropsString) {
            const groupProps = parseJSON(groupPropsString)
            const groupKey = `group_${index}` as keyof HogFunctionFilterGlobals

            if (groupKey in response) {
                ;(response as any)[groupKey] = {
                    properties: groupProps,
                }
            }
        }
    })

    for (let i = 0; i < 5; i++) {
        const groupIdKey = `$group_${i}` as keyof HogFunctionFilterGlobals
        const groupIdValue = properties[groupIdKey]

        if (groupIdValue && groupIdKey in response) {
            ;(response as any)[groupIdKey] = groupIdValue
        }
    }

    if (elementsChain) {
        const cache: Record<string, any> = {}
        Object.defineProperties(response, {
            elements_chain_href: {
                get: () => {
                    cache.elements_chain_href ??= getElementsChainHref(elementsChain)
                    return cache.elements_chain_href
                },
            },
            elements_chain_texts: {
                get: () => {
                    cache.elements_chain_texts ??= getElementsChainTexts(elementsChain)
                    return cache.elements_chain_texts
                },
            },
            elements_chain_ids: {
                get: () => {
                    cache.elements_chain_ids ??= getElementsChainIds(elementsChain)
                    return cache.elements_chain_ids
                },
            },
            elements_chain_elements: {
                get: () => {
                    cache.elements_chain_elements ??= getElementsChainElements(elementsChain)
                    return cache.elements_chain_elements
                },
            },
        })
    }

    return response
}

export function convertToHogFunctionFilterGlobal(
    globals: Pick<HogFunctionInvocationGlobals, 'event' | 'person' | 'groups' | 'variables'>
): HogFunctionFilterGlobals {
    const properties = globals.event.properties ?? {}
    const elementsChain = globals.event.elements_chain ?? properties['$elements_chain']

    const response: HogFunctionFilterGlobals = {
        event: globals.event.event,
        uuid: globals.event.uuid,
        elements_chain: elementsChain,
        elements_chain_href: '',
        elements_chain_texts: [] as string[],
        elements_chain_ids: [] as string[],
        elements_chain_elements: [] as string[],
        timestamp: globals.event.timestamp,
        properties,
        person: globals.person ? { id: globals.person.id, properties: globals.person.properties } : null,
        pdi: globals.person
            ? {
                  distinct_id: globals.event.distinct_id,
                  person_id: globals.person.id,
                  person: { id: globals.person.id, properties: globals.person.properties },
              }
            : null,
        distinct_id: globals.event.distinct_id,
        $group_0: null,
        $group_1: null,
        $group_2: null,
        $group_3: null,
        $group_4: null,
        group_0: {
            properties: {},
        },
        group_1: {
            properties: {},
        },
        group_2: {
            properties: {},
        },
        group_3: {
            properties: {},
        },
        group_4: {
            properties: {},
        },
        variables: globals.variables || {},
    }

    for (const group of Object.values(globals.groups || {})) {
        const groupKey = `group_${group.index}`

        if (groupKey in response) {
            ;(response as any)[groupKey] = {
                properties: group.properties,
            }
        }

        const groupIdKey = `$group_${group.index}`

        if (groupIdKey in response) {
            ;(response as any)[groupIdKey] = group.id
        }
    }

    if (elementsChain) {
        const cache: Record<string, any> = {}
        Object.defineProperties(response, {
            elements_chain_href: {
                get: () => {
                    cache.elements_chain_href ??= getElementsChainHref(elementsChain)
                    return cache.elements_chain_href
                },
            },
            elements_chain_texts: {
                get: () => {
                    cache.elements_chain_texts ??= getElementsChainTexts(elementsChain)
                    return cache.elements_chain_texts
                },
            },
            elements_chain_ids: {
                get: () => {
                    cache.elements_chain_ids ??= getElementsChainIds(elementsChain)
                    return cache.elements_chain_ids
                },
            },
            elements_chain_elements: {
                get: () => {
                    cache.elements_chain_elements ??= getElementsChainElements(elementsChain)
                    return cache.elements_chain_elements
                },
            },
        })
    }

    return response
}

const HOG_FILTERING_TIMEOUT_MS = 100

export function rejectsEventName(filters: HogFunctionType['filters'], eventName: string): boolean {
    if (!filters?.events?.length || filters.actions?.length) {
        return false
    }
    return !filters.events.some(
        (eventFilter) => eventFilter.type !== 'events' || eventFilter.id == null || eventFilter.id === eventName
    )
}

export const filteredMetric = (source: { team_id: number; id: string }): MinimalAppMetric => ({
    team_id: source.team_id,
    app_source_id: source.id,
    metric_kind: 'other',
    metric_name: 'filtered',
    count: 1,
})

export type FilterCaller =
    | 'build_hog_function_invocations'
    | 'build_hogflow_invocations'
    | 'execute_hog_function'
    | 'hogflow_conditional_branch'
    | 'hogflow_conversion'
    | 'hogflow_exit_condition'
    | 'hogflow_skip_action'
    | 'hogflow_trigger_action'
    | 'transformation'

export async function filterFunctionInstrumented(options: {
    fn: HogFunctionType | HogFlow
    filterGlobals: HogFunctionFilterGlobals
    filters: HogFunctionType['filters']
    caller: FilterCaller
}): Promise<HogFilterResult> {
    const { fn, filters, filterGlobals, caller } = options
    const type = 'type' in fn ? fn.type : 'hogflow'
    const fnKind = 'type' in fn ? 'HogFunction' : 'HogFlow'
    const logs: LogEntry[] = []
    const metrics: MinimalAppMetric[] = []

    let execResult: ExecResult | undefined
    const result: HogFilterResult = {
        match: false,
        logs,
        metrics,
    }

    let reason: FilterErrorReason = 'unknown'

    try {
        const filterKeys = Object.keys(filters ?? {}).filter((key) => key !== 'bytecode_contract')
        if (filters && filterKeys.length === 1 && 'bytecode' in filters) {
            hogFunctionPreFilterCounter.inc({ result: 'bytecode_execution_skipped__no_filters' })
            result.match = true
            return result
        }

        reason = 'prefilter'
        if (rejectsEventName(filters, filterGlobals.event)) {
            hogFunctionPreFilterCounter.inc({ result: 'bytecode_execution_skipped__pre_filtered_out' })
            result.match = false
            metrics.push(filteredMetric(fn))
            return result
        }

        if (!filters?.bytecode) {
            reason = filters?.bytecode_error ? 'not_compiled' : 'no_bytecode'
            throw new Error('Filters were not compiled correctly and so could not be executed')
        }

        reason = 'vm_error'
        const execHogOutcome = await execHog(filters.bytecode, { globals: filterGlobals })

        if (execHogOutcome) {
            hogFunctionFilterDuration.observe({ type }, execHogOutcome.durationMs)
        }

        if (execHogOutcome.durationMs > HOG_FILTERING_TIMEOUT_MS) {
            logger.error('🦔', `[${fnKind}] Filter took longer than expected`, {
                functionId: fn.id,
                functionName: fn.name,
                teamId: fn.team_id,
                duration: execHogOutcome.durationMs,
                eventId: filterGlobals.uuid,
            })
        }

        execResult = execHogOutcome.execResult

        if (!execHogOutcome.execResult || execHogOutcome.error || execHogOutcome.execResult.error) {
            throw execHogOutcome.error ?? execHogOutcome.execResult?.error ?? new Error('Unknown error')
        }

        hogFunctionFilterOutcomes.inc({
            result: JSON.stringify(execHogOutcome.execResult.result),
            result_type: typeof execHogOutcome.execResult.result,
        })

        result.match = typeof execHogOutcome.execResult.result === 'boolean' && execHogOutcome.execResult.result

        if (!result.match) {
            metrics.push(filteredMetric(fn))
        }
    } catch (error) {
        const errorClass = classifyFilterError(error, reason, filters)
        hogFunctionFilterErrors.inc({ caller, type, reason, class: errorClass })

        logger.debug('🦔', `[${fnKind}] Error filtering function`, {
            functionId: fn.id,
            functionName: fn.name,
            teamId: fn.team_id,
            error: error.message,
            result: execResult,
        })

        metrics.push({
            team_id: fn.team_id,
            app_source_id: fn.id,
            metric_kind: 'other',
            metric_name: 'filtering_failed',
            count: 1,
        })

        logs.push({
            team_id: fn.team_id,
            log_source: fnKind === 'HogFunction' ? 'hog_function' : 'hog_flow',
            log_source_id: fn.id,
            instance_id: new UUIDT().toString(),
            timestamp: DateTime.now(),
            level: 'error',
            message: `Error filtering event ${filterGlobals.uuid ?? ''}: ${error.message}`,
        })
        result.error = error.message
        result.errorClass = errorClass
    }
    return result
}

function classifyFilterError(
    error: unknown,
    reason: FilterErrorReason,
    filters: HogFunctionType['filters']
): HogErrorClass {
    switch (reason) {
        case 'not_compiled':
        case 'no_bytecode':
            return 'legacy'
        case 'vm_error':
            return classifyHogError(error, {
                bytecodeContract: filters?.bytecode_contract,
                runtimeContract: currentRuntimeContractHash(),
            })
        case 'prefilter':
        case 'unknown':
            return 'platform'
    }
}
