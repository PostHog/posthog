import { Message } from 'node-rdkafka'

import { parseJSON } from '~/common/utils/json-parse'

import type { RawClickHouseEvent } from '../../../types'
import type { InvocationBuildFailure } from '../../types'
import { isOurFailure } from './cdp-dead-letter.service'

export interface DeadLetterRecord {
    hogFunctionIds: string[]
    hogFlowIds: string[]
    kinds: SourceKind[]
}

export type SourceKind = 'hog_function' | 'hog_flow'

function headerValues(message: Message): Record<string, string> {
    const values: Record<string, string> = {}
    for (const header of message.headers ?? []) {
        for (const [key, value] of Object.entries(header)) {
            if (value === undefined) {
                continue
            }
            values[key] = Buffer.isBuffer(value) ? value.toString() : String(value)
        }
    }
    return values
}

function idList(value: string | undefined): string[] {
    return (value ?? '')
        .split(',')
        .map((id) => id.trim())
        .filter(Boolean)
}

export function readDeadLetterRecord(message: Message): DeadLetterRecord | null {
    const headers = headerValues(message)
    if (!headers.dlq_step || !message.value) {
        return null
    }

    return {
        hogFunctionIds: idList(headers.dlq_hog_function_ids),
        hogFlowIds: idList(headers.dlq_hog_flow_ids),
        kinds: idList(headers.dlq_kinds).filter(
            (kind): kind is SourceKind => kind === 'hog_function' || kind === 'hog_flow'
        ),
    }
}

export function replayTargetIds(record: DeadLetterRecord): Set<string> | null {
    const named = [...record.hogFunctionIds, ...record.hogFlowIds]
    return named.length ? new Set(named) : null
}

export function replayTargetKinds(record: DeadLetterRecord): Set<SourceKind> | null {
    return record.kinds.length ? new Set(record.kinds) : null
}

export function readParkedEvent(message: Message): RawClickHouseEvent | null {
    if (!message.value) {
        return null
    }
    const event = parseJSON(message.value.toString()) as RawClickHouseEvent
    return event.team_id ? event : null
}

export function partitionReplayFailures(failures: InvocationBuildFailure[]): {
    blocking: InvocationBuildFailure[]
    unreplayable: number
} {
    const blocking = failures.filter(isOurFailure)
    return { blocking, unreplayable: failures.length - blocking.length }
}
