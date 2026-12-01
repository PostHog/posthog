import { Message } from 'node-rdkafka'

import { EVENT_NAME_HEADER, TEAM_ID_HEADER } from '~/common/kafka/headers'
import { logger } from '~/common/utils/logger'
import { isValidTeamId } from '~/common/utils/team-manager'

import { Team } from '../../types'
import { HogFunctionInvocationGlobals } from '../types'
import { counterParseError } from './metrics'

export function assertTeamId<T extends { team_id: unknown }>(message: T): T {
    if (!isValidTeamId(message.team_id)) {
        throw new Error('invalid_team_id')
    }
    return message
}

export function readTeamIdHeader(message: Message): number | null {
    const value = readHeader(message, TEAM_ID_HEADER)
    if (value === null) {
        return null
    }
    const teamId = Number(value)
    return isValidTeamId(teamId) ? teamId : null
}

export function readEventNameHeader(message: Message): string | null {
    return readHeader(message, EVENT_NAME_HEADER)
}

function readHeader(message: Message, name: string): string | null {
    for (const header of message.headers ?? []) {
        const value = header[name]
        if (value !== undefined) {
            return value.toString()
        }
    }
    return null
}

function errorMessage(e: unknown): string {
    return e instanceof Error ? e.message : String(e)
}

export function skipIfMalformed<T>(errorLog: string, step: () => T, onError?: (error: string) => void): T | null {
    try {
        return step()
    } catch (e) {
        const error = errorMessage(e)
        logger.error(errorLog, e)
        counterParseError.labels({ error }).inc()
        onError?.(error)
        return null
    }
}

type ParsedMessage<TLoaded> = {
    teamId: unknown
    toGlobals: (loaded: TLoaded) => HogFunctionInvocationGlobals | null
}

export type ParseBatchOptions<TLoaded = Team> = {
    errorLog: string
    parse: (message: Message) => ParsedMessage<TLoaded> | null
    loadTeam: (teamId: number) => Promise<TLoaded | null>
    onInvalidTeamId?: () => void
    onError?: (message: Message, error: string) => void
    parkLookupError?: (message: Message, error: string) => boolean
}

export async function parseBatch<TLoaded = Team>(
    messages: Message[],
    { errorLog, parse, loadTeam, onInvalidTeamId, onError, parkLookupError }: ParseBatchOptions<TLoaded>
): Promise<HogFunctionInvocationGlobals[]> {
    const results = await Promise.all(
        messages.map(async (message) => {
            const reportError = onError && ((error: string) => onError(message, error))
            const parsed = skipIfMalformed(
                errorLog,
                () => {
                    const parsed = parse(message)
                    if (!parsed) {
                        return null
                    }
                    const { teamId, toGlobals } = parsed
                    if (isValidTeamId(teamId)) {
                        return { teamId, toGlobals }
                    }
                    if (!onInvalidTeamId) {
                        throw new Error('invalid_team_id')
                    }
                    onInvalidTeamId()
                    return null
                },
                reportError
            )
            if (!parsed) {
                return null
            }
            const loaded = await loadTeam(parsed.teamId).catch((e) => {
                if (e?.isRetriable === true || !parkLookupError?.(message, errorMessage(e))) {
                    throw e
                }
                logger.error('Error looking up team data', e)
                return null
            })
            if (!loaded) {
                return null
            }
            return skipIfMalformed(errorLog, () => parsed.toGlobals(loaded), reportError)
        })
    )
    return results.filter((globals): globals is HogFunctionInvocationGlobals => globals !== null)
}
