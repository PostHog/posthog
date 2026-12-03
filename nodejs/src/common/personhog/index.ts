import type { CommonConfig } from '~/common/config'
import { GroupRepository } from '~/common/groups/repositories/group-repository.interface'
import { ConsistentPersonReader, PersonRepository } from '~/common/persons/repositories/person-repository'
import { logger } from '~/common/utils/logger'

import { PersonHogClient, parseRolloutTeamIds } from './client'
import { PersonHogGroupRepository } from './personhog-group-repository'
import { PersonHogPersonReadRepository } from './personhog-person-read-repository'
import { PersonHogPersonRepository } from './personhog-person-repository'

export { PersonHogClient } from './client'
export type { PersonHogClientConfig } from './client'
export { PersonHogGroupRepository } from './personhog-group-repository'
export { PersonHogPersonRepository } from './personhog-person-repository'

/** PersonHog gRPC client config */
export type PersonHogConfig = Pick<
    CommonConfig,
    | 'PERSONHOG_ENABLED'
    | 'PERSONHOG_ADDR'
    | 'PERSONHOG_LEADER_ADDR'
    | 'PERSONHOG_IDENTITY_ADDR'
    | 'PERSONS_STORE_MODE'
    | 'PERSONHOG_GROUPS_ROLLOUT_PERCENTAGE'
    | 'PERSONHOG_GROUPS_ROLLOUT_TEAM_IDS'
    | 'PERSONHOG_PERSONS_ROLLOUT_PERCENTAGE'
    | 'PERSONHOG_PERSONS_ROLLOUT_TEAM_IDS'
    | 'PERSONHOG_TLS'
    | 'PERSONHOG_TIMEOUT_MS'
    | 'PERSONHOG_IDENTITY_TIMEOUT_MS'
    | 'PERSONHOG_MERGE_TIMEOUT_MS'
    | 'PERSONHOG_BATCH_CREATE_ENABLED'
    | 'PERSONHOG_BATCH_CREATE_WINDOW_MS'
    | 'PERSONHOG_BATCH_CREATE_MAX_SIZE'
    | 'PERSONHOG_BATCH_CREATE_MAX_BYTES'
    | 'PERSONHOG_READ_MAX_BYTES'
    | 'PERSONHOG_WRITE_MAX_BYTES'
    | 'PERSONHOG_PING_INTERVAL_MS'
    | 'PERSONHOG_PING_TIMEOUT_MS'
    | 'PERSONHOG_PING_IDLE_CONNECTION'
    | 'PERSONHOG_IDLE_CONNECTION_TIMEOUT_MS'
    | 'PERSONHOG_STATE_MONITOR_POLL_INTERVAL_MS'
    | 'PERSONHOG_INITIAL_STREAM_WINDOW_BYTES'
    | 'PERSONHOG_INITIAL_CONNECTION_WINDOW_BYTES'
    | 'PLUGIN_SERVER_MODE'
>

export function createPersonHogClient(
    config: PersonHogConfig,
    target: { addr: string; clientName: string } = {
        addr: config.PERSONHOG_ADDR,
        clientName: config.PLUGIN_SERVER_MODE ?? 'unknown',
    }
): PersonHogClient | null {
    if (!config.PERSONHOG_ENABLED || !target.addr) {
        return null
    }

    logger.info('🔌', `PersonHog gRPC client connecting to ${target.addr}`)

    return PersonHogClient.fromConfig({
        addr: target.addr,
        clientName: target.clientName,
        useTls: config.PERSONHOG_TLS,
        timeoutMs: config.PERSONHOG_TIMEOUT_MS,
        readMaxBytes: config.PERSONHOG_READ_MAX_BYTES,
        writeMaxBytes: config.PERSONHOG_WRITE_MAX_BYTES,
        pingIntervalMs: config.PERSONHOG_PING_INTERVAL_MS,
        pingTimeoutMs: config.PERSONHOG_PING_TIMEOUT_MS,
        pingIdleConnection: config.PERSONHOG_PING_IDLE_CONNECTION,
        idleConnectionTimeoutMs: config.PERSONHOG_IDLE_CONNECTION_TIMEOUT_MS,
        stateMonitorPollIntervalMs: config.PERSONHOG_STATE_MONITOR_POLL_INTERVAL_MS,
        initialStreamWindowBytes: config.PERSONHOG_INITIAL_STREAM_WINDOW_BYTES,
        initialConnectionWindowBytes: config.PERSONHOG_INITIAL_CONNECTION_WINDOW_BYTES,
    })
}

/**
 * The reader a caller re-reads a person from when the replica's copy may be behind, or none
 * when the deployment asks for no such read. `throughFollowers` reads on `client`, whose
 * router sends the read to a changelog follower; without it the read goes to the leader
 * router at `PERSONHOG_LEADER_ADDR`.
 */
export function createConsistentPersonReader(
    config: PersonHogConfig,
    client: PersonHogClient,
    clientLabel: string,
    throughFollowers: boolean
): ConsistentPersonReader | undefined {
    if (throughFollowers) {
        return new PersonHogPersonReadRepository(client, clientLabel, 'eventual')
    }
    // Its own client name keeps the connection metrics of the two routers apart.
    const leaderLabel = `${clientLabel}-leader`
    const leaderClient = createPersonHogClient(config, { addr: config.PERSONHOG_LEADER_ADDR, clientName: leaderLabel })
    return leaderClient ? new PersonHogPersonReadRepository(leaderClient, leaderLabel) : undefined
}

export function buildGroupRepository(
    grpcClient: PersonHogClient | null,
    postgresGroupRepository: GroupRepository,
    rolloutPercentage: number,
    rolloutTeamIdsRaw: string,
    clientLabel: string
): GroupRepository {
    const rolloutTeamIds = parseRolloutTeamIds(rolloutTeamIdsRaw)
    if (grpcClient && (rolloutPercentage > 0 || rolloutTeamIds.size > 0)) {
        logger.info(
            '🔌',
            `PersonHog gRPC (groups) rollout at ${rolloutPercentage}%` +
                (rolloutTeamIds.size > 0 ? `, team IDs: [${[...rolloutTeamIds].join(', ')}]` : '')
        )
        return new PersonHogGroupRepository(
            postgresGroupRepository,
            grpcClient,
            rolloutPercentage,
            rolloutTeamIds,
            clientLabel
        )
    }
    return postgresGroupRepository
}

export function buildPersonRepository(
    grpcClient: PersonHogClient | null,
    postgresPersonRepository: PersonRepository,
    rolloutPercentage: number,
    rolloutTeamIdsRaw: string,
    clientLabel: string
): PersonRepository {
    const rolloutTeamIds = parseRolloutTeamIds(rolloutTeamIdsRaw)
    if (grpcClient && (rolloutPercentage > 0 || rolloutTeamIds.size > 0)) {
        logger.info(
            '🔌',
            `PersonHog gRPC (persons) rollout at ${rolloutPercentage}%` +
                (rolloutTeamIds.size > 0 ? `, team IDs: [${[...rolloutTeamIds].join(', ')}]` : '')
        )
        return new PersonHogPersonRepository(
            postgresPersonRepository,
            grpcClient,
            rolloutPercentage,
            rolloutTeamIds,
            clientLabel
        )
    }
    return postgresPersonRepository
}
