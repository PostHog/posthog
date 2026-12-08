import { randomUUID } from 'crypto'
import { DateTime } from 'luxon'
import { Message } from 'node-rdkafka'

import { PostgresRouter } from '~/common/utils/db/postgres'
import { UUIDT } from '~/common/utils/utils'
import { getTeamMemberUserId, insertRow, uniqueTestId } from '~/tests/helpers/sql'

import { ClickHousePerson, ClickHouseTimestamp, ProjectId, RawClickHouseEvent, Team } from '../../types'
import { CohortMembershipChange } from '../consumers/cdp-cohort-membership.consumer'
import { CdpInternalEvent } from '../schema'
import { compileHog } from '../templates/compiler'
import {
    CyclotronJobInvocationHogFunction,
    CyclotronJobQueueKind,
    DBHogFunctionTemplate,
    HogFunctionInvocationGlobals,
    HogFunctionInvocationGlobalsWithInputs,
    HogFunctionTemplateCompiled,
    HogFunctionType,
    IntegrationType,
} from '../types'
import { signBytecode } from '../utils/hog-bytecode-signature'

export const SAMPLE_GLOBALS = {
    event: {
        uuid: 'uuid',
        event: 'test',
        distinct_id: 'distinct_id',
        properties: {
            email: 'test@posthog.com',
        },
        elements_chain: '',
        timestamp: '',
        url: '',
    },
    project: {
        id: 1,
        name: 'test',
        url: 'http://localhost:8000/projects/1',
    },
}

export const createHogFunction = (hogFunction: Partial<HogFunctionType>) => {
    const item: HogFunctionType = {
        id: randomUUID(),
        type: 'destination',
        name: 'Hog Function',
        team_id: 1,
        enabled: true,
        hog: '',
        bytecode: [],
        ...hogFunction,
    } as HogFunctionType

    return item
}

export const createIntegration = (integration: Partial<IntegrationType>) => {
    const item: IntegrationType = {
        team_id: 1,
        id: integration.id ?? uniqueTestId(),
        kind: integration.kind ?? 'slack',
        config: {},
        sensitive_config: {},
        ...integration,
    }

    return item
}

export const createIncomingEvent = (teamId: number, data: Partial<RawClickHouseEvent>): RawClickHouseEvent => {
    return {
        team_id: teamId,
        project_id: teamId as ProjectId,
        created_at: new Date().toISOString() as ClickHouseTimestamp,
        elements_chain: '[]',
        person_created_at: new Date().toISOString() as ClickHouseTimestamp,
        person_properties: '{}',
        distinct_id: 'distinct_id_1',
        uuid: randomUUID(),
        event: '$pageview',
        timestamp: new Date().toISOString() as ClickHouseTimestamp,
        properties: '{}',
        person_mode: 'full',
        historical_migration: false,
        ...data,
    }
}

export const createKafkaMessage = (event: any, overrides: Partial<Message> = {}): Message => {
    return {
        partition: 1,
        topic: 'test',
        offset: 0,
        timestamp: overrides.timestamp ?? Date.now(),
        size: 1,
        ...overrides,
        value: Buffer.from(JSON.stringify(event)),
    }
}

export const createInternalEvent = (teamId: number, data: Partial<CdpInternalEvent>): CdpInternalEvent => {
    return {
        team_id: teamId,
        event: {
            timestamp: DateTime.now().toISO(),
            properties: {},
            uuid: randomUUID(),
            event: '$pageview',
            distinct_id: 'distinct_id',
        },
        ...data,
    }
}

export const createClickhousePerson = (teamId: number, data: Partial<ClickHousePerson>): ClickHousePerson => {
    return {
        team_id: teamId,
        id: randomUUID(),
        created_at: new Date().toISOString(),
        properties: JSON.stringify({
            email: 'test@posthog.com',
        }),
        is_identified: 1,
        is_deleted: 0,
        timestamp: new Date().toISOString(),
        version: 1,
        last_seen_at: null,
        ...data,
    }
}

export const insertHogFunction = async (
    postgres: PostgresRouter,
    team_id: Team['id'],
    hogFunction: Partial<HogFunctionType> = {}
): Promise<HogFunctionType> => {
    // This is only used for testing so we need to override some values
    const createdById = await getTeamMemberUserId(postgres, team_id)

    const res = await insertRow(postgres, 'posthog_hogfunction', {
        ...createHogFunction({
            ...hogFunction,
            team_id: team_id,
        }),
        description: '',
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
        created_by_id: createdById,
        deleted: false,
    })
    return res
}

export const createHogFunctionTemplate = (
    hogFunctionTemplate: Partial<HogFunctionTemplateCompiled>
): HogFunctionTemplateCompiled => {
    return {
        id: randomUUID(),
        status: 'stable',
        free: true,
        type: 'destination',
        name: 'Hog Function Template',
        description: 'Hog Function Template',
        code_language: 'hog',
        code: 'Hog Function Template',
        inputs_schema: [],
        category: [],
        bytecode: [],
        ...hogFunctionTemplate,
    }
}

export const insertHogFunctionTemplate = async (
    postgres: PostgresRouter,
    hogFunctionTemplate: Partial<HogFunctionTemplateCompiled> = {},
    options: { signingKey?: string } = {}
): Promise<DBHogFunctionTemplate> => {
    // This is only used for testing so we need to override some values

    const template = createHogFunctionTemplate({
        ...hogFunctionTemplate,
    })
    if (template.code_language === 'hog') {
        template.bytecode = await compileHog(template.code)
    }

    const res = await insertRow(
        postgres,
        'posthog_hogfunctiontemplate',
        {
            id: randomUUID(),
            template_id: template.id,
            sha: 'sha',
            name: template.name,
            description: template.description,
            code: template.code,
            code_language: template.code_language,
            status: template.status,
            free: template.free,
            category: template.category,
            icon_url: template.icon_url,
            filters: template.filters,
            masking: template.masking,
            mappings: template.mappings,
            bytecode: template.bytecode,
            bytecode_sig: options.signingKey ? signBytecode('template', template.bytecode, options.signingKey) : null,
            inputs_schema: template.inputs_schema,
            type: template.type,
            created_at: new Date().toISOString(),
            updated_at: new Date().toISOString(),
        },
        // Templates are global, so a suite that no longer wipes the database re-inserts its own.
        `ON CONFLICT (template_id, sha) DO UPDATE SET updated_at = EXCLUDED.updated_at`
    )
    return res
}

export const insertIntegration = async (
    postgres: PostgresRouter,
    team_id: Team['id'],
    integration: Partial<IntegrationType> = {}
): Promise<IntegrationType> => {
    const createdById = await getTeamMemberUserId(postgres, team_id)
    const res = await insertRow(postgres, 'posthog_integration', {
        ...createIntegration({
            ...integration,
            team_id: team_id,
        }),
        errors: '',
        created_at: new Date().toISOString(),
        created_by_id: createdById,
        repository_cache: JSON.stringify([]),
    })
    return res
}

export const createHogExecutionGlobals = (
    data: Partial<HogFunctionInvocationGlobals> = {}
): HogFunctionInvocationGlobals => {
    return {
        groups: {},
        ...data,
        person: {
            id: 'uuid',
            name: 'test',
            url: 'http://localhost:8000/persons/1',
            properties: {
                email: 'test@posthog.com',
                first_name: 'Pumpkin',
            },
            ...data.person,
        },
        project: {
            id: 1,
            name: 'test',
            url: 'http://localhost:8000/projects/1',
            ...data.project,
        },
        event: {
            uuid: 'uuid',
            event: 'test',
            elements_chain: '',
            distinct_id: 'distinct_id',
            url: 'http://localhost:8000/events/1',
            properties: {
                $lib_version: '1.2.3',
            },
            timestamp: new Date().toISOString(),
            ...data.event,
        },
    }
}

export const createExampleInvocation = (
    _hogFunction: Partial<HogFunctionType> = {},
    _globals: Partial<HogFunctionInvocationGlobalsWithInputs> = {},
    queue: CyclotronJobQueueKind = 'hog'
): CyclotronJobInvocationHogFunction => {
    const hogFunction = createHogFunction(_hogFunction)
    // Add the source of the trigger to the globals

    const globals = createHogExecutionGlobals(_globals)
    globals.source = {
        name: hogFunction.name ?? `Hog function: ${hogFunction.id}`,
        url: `${globals.project.url}/pipeline/destinations/hog-${hogFunction.id}/configuration/`,
    }

    return {
        id: new UUIDT().toString(),
        state: {
            globals: globals as HogFunctionInvocationGlobalsWithInputs,
            timings: [],
            attempts: 0,
        },
        teamId: hogFunction.team_id,
        functionId: hogFunction.id,
        hogFunction,
        queue,
        queuePriority: 0,
    }
}

// Cohort Membership Test Helpers
export const createCohortMembershipEvent = (
    overrides: Partial<CohortMembershipChange> = {}
): CohortMembershipChange => {
    return {
        person_id: new UUIDT().toString(),
        cohort_id: 1,
        team_id: 1,
        status: 'entered',
        ...overrides,
    }
}

export const createCohortMembershipEvents = (events: Partial<CohortMembershipChange>[]): CohortMembershipChange[] => {
    return events.map((event) => createCohortMembershipEvent(event))
}

export const createSweepFloorRecord = (overrides: Record<string, unknown> = {}): Record<string, unknown> => {
    return {
        type: 'sweep_floor',
        team_id: 1,
        cohort_id: 1,
        run_id: new UUIDT().toString(),
        threshold: '2026-09-21 03:00:00.214331',
        partitions: 64,
        ...overrides,
    }
}

export interface CohortMembershipRecord {
    team_id: number
    cohort_id: number
    person_id: string
    in_cohort: boolean
    last_updated?: Date
    version?: string
}

export const insertCohortMembership = async (
    db: PostgresRouter,
    membership: Partial<CohortMembershipRecord>
): Promise<CohortMembershipRecord> => {
    const record: CohortMembershipRecord = {
        team_id: 1,
        cohort_id: 1,
        person_id: new UUIDT().toString(),
        in_cohort: true,
        ...membership,
    }

    // insertRow now automatically determines the correct database based on table name
    return await insertRow(db, 'cohort_membership', record)
}

export const insertCohortMemberships = async (
    db: PostgresRouter,
    memberships: Partial<CohortMembershipRecord>[]
): Promise<CohortMembershipRecord[]> => {
    const results = []
    for (const membership of memberships) {
        results.push(await insertCohortMembership(db, membership))
    }
    return results
}

export const insertBatchExport = async (postgres: PostgresRouter, team_id: Team['id'], id: string): Promise<any> => {
    const destination = await insertBatchExportDestination(postgres)
    const res = await insertRow(postgres, 'posthog_batchexport', {
        id: id,
        team_id: team_id,
        destination_id: destination.id,
        name: 'test-batch-export',
        interval: 'hour',
        paused: false,
        deleted: false,
        created_at: new Date().toISOString(),
        last_updated_at: new Date().toISOString(),
        timezone: 'UTC',
    })
    return res
}

export const insertBatchExportDestination = async (postgres: PostgresRouter): Promise<any> => {
    const res = await insertRow(postgres, 'posthog_batchexportdestination', {
        id: new UUIDT().toString(),
        type: 'AwsS3',
        config: {},
        integration_id: null,
        created_at: new Date().toISOString(),
        last_updated_at: new Date().toISOString(),
    })
    return res
}
