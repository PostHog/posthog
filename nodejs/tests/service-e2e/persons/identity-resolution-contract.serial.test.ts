// Serial: the PersonHog stack binds fixed ports.
import { DateTime } from 'luxon'
import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'
import path from 'node:path'

import { defaultConfig } from '~/common/config/config'
import { fetchDistinctIdValues } from '~/common/persons/repositories/test-helpers'
import { parseJSON } from '~/common/utils/json-parse'
import { AnalyticsTestIngester } from '~/tests/helpers/analytics-test-ingester'
import { Clickhouse } from '~/tests/helpers/clickhouse'
import { waitForExpect } from '~/tests/helpers/expectations'
import {
    EventBuilder,
    IngestionTestConfig,
    TeamIngesterTestContext,
    createKafkaMessages,
    createTestWithTeamIngester,
    ensureIngestionE2EInfraReady,
    fetchEvents,
    fetchIngestionWarnings,
    waitForKafkaMessages,
} from '~/tests/helpers/ingestion-e2e'
import { PersonhogTestStack, startPersonhogTestStack } from '~/tests/helpers/personhog-stack'
import { fetchPostgresPersons } from '~/tests/helpers/sql'

jest.mock('~/common/utils/token-bucket', () => ({
    IngestionWarningLimiter: { consume: jest.fn().mockReturnValue(true) },
}))

jest.mock('~/common/utils/logger')

jest.setTimeout(300_000)

interface ContractEvent {
    event: string
    distinct_id: string
    properties?: Record<string, unknown>
    timestamp?: string
}

interface ContractPerson {
    distinct_ids: string[]
    is_identified: boolean
    properties?: Record<string, unknown>
    created_at?: string
}

interface ContractOutcome {
    persons: ContractPerson[]
    warnings: string[]
    when_events?: 'dropped' | 'dead_lettered'
}

interface ContractCase {
    id: string
    scenario: string
    config?: { merge_distinct_id_limit?: number }
    given: ContractEvent[]
    when: ContractEvent[]
    then: ContractOutcome
    mirrors?: { feature: string; scenario: string }
    /** What the mirrored SDK scenario means to produce, present only where ingestion does something else. */
    intended?: ContractOutcome
}

interface ValueTable {
    scenario: string
    then: ContractOutcome
    values: string[]
}

interface ContractExamples {
    cases: ContractCase[]
    blocked_source_cases: { when: ContractEvent; blocked: ValueTable; linkable: ValueTable }
}

const FIXTURE_DIR = path.resolve(__dirname, '../../fixtures/identity-resolution-contract')
const EXAMPLES_FILE = 'identity-resolution.examples.json'
const VALUE_PLACEHOLDER = '<value>'

const examplesBytes = readFileSync(path.join(FIXTURE_DIR, EXAMPLES_FILE))
const examples = parseJSON(examplesBytes.toString('utf8')) as ContractExamples

let startedStack: Promise<PersonhogTestStack> | undefined
const personhogStack = (): Promise<PersonhogTestStack> =>
    (startedStack ??= startPersonhogTestStack({
        personsDatabaseUrl: defaultConfig.PERSONS_DATABASE_URL,
        kafkaHosts: defaultConfig.KAFKA_HOSTS,
    }))

afterAll(async () => {
    await (await startedStack)?.stop()
})

type Context = TeamIngesterTestContext<AnalyticsTestIngester>

function serverConfig(config: ContractCase['config']): Partial<IngestionTestConfig> {
    return config?.merge_distinct_id_limit === undefined
        ? {}
        : { PERSON_MERGE_MOVE_DISTINCT_ID_LIMIT: config.merge_distinct_id_limit }
}

/** One batch per event, because the contract defines an outcome for events processed in order. */
async function replay({ ingester, team, token, kafkaProducer }: Context, events: ContractEvent[]): Promise<string[]> {
    const uuids: string[] = []
    for (const event of events) {
        const builder = new EventBuilder(team, event.distinct_id)
            .withEvent(event.event)
            .withProperties(event.properties ?? {})
        if (event.timestamp) {
            builder.withOverrides({ timestamp: event.timestamp })
        }
        const built = builder.build()
        uuids.push(built.uuid)
        await ingester.handleKafkaBatch(createKafkaMessages([built], token))
    }
    await waitForKafkaMessages(kafkaProducer)
    return uuids
}

const byFirstDistinctId = (a: { distinct_ids: string[] }, b: { distinct_ids: string[] }): number =>
    a.distinct_ids[0] < b.distinct_ids[0] ? -1 : 1

const utcIso = (timestamp: string): string | null => DateTime.fromISO(timestamp, { zone: 'utc' }).toISO()

async function observedPersons({ infra, team }: Context): Promise<Required<ContractPerson>[]> {
    const persons = await fetchPostgresPersons(infra.postgres, team.id)
    const observed = await Promise.all(
        persons.map(async (person) => ({
            distinct_ids: (await fetchDistinctIdValues(infra.postgres, person)).sort(),
            is_identified: person.is_identified,
            properties: person.properties,
            created_at: person.created_at.toISO()!,
        }))
    )
    return observed.sort(byFirstDistinctId)
}

function expectedPersons(persons: ContractPerson[]): unknown[] {
    return persons
        .map((person) => ({ ...person, distinct_ids: [...person.distinct_ids].sort() }))
        .sort(byFirstDistinctId)
        .map((person) => ({
            distinct_ids: person.distinct_ids,
            is_identified: person.is_identified,
            properties: expect.objectContaining(person.properties ?? {}),
            created_at: person.created_at ? utcIso(person.created_at) : expect.any(String),
        }))
}

async function expectOutcome(
    context: Context,
    clickhouse: Clickhouse,
    whenUuids: string[],
    outcome: ContractOutcome
): Promise<void> {
    await waitForExpect(async () => {
        expect(await observedPersons(context)).toEqual(expectedPersons(outcome.persons))

        const warnings = await fetchIngestionWarnings(clickhouse, context.team.id)
        const emittedByWhen = warnings
            .filter((warning) => whenUuids.includes(warning.details?.eventUuid))
            .map((warning) => warning.type)
        expect([...new Set(emittedByWhen)].sort()).toEqual([...outcome.warnings].sort())

        const stored = (await fetchEvents(clickhouse, context.team.id)).map((event) => event.uuid)
        expect(whenUuids.filter((uuid) => stored.includes(uuid))).toEqual(outcome.when_events ? [] : whenUuids)
    })
}

/**
 * Every value of a table in one project. Each value gets its own target, so the persons of
 * different values stay apart.
 */
function tableAsCase(template: ContractEvent, table: ValueTable): Pick<ContractCase, 'when' | 'then'> {
    const targetFor = (index: number): string => `${template.distinct_id}/${index}`
    const substitute = (text: string, value: string, index: number): string =>
        text === VALUE_PLACEHOLDER ? value : text === template.distinct_id ? targetFor(index) : text

    return {
        when: table.values.map((value, index) => ({
            ...template,
            distinct_id: targetFor(index),
            properties: Object.fromEntries(
                Object.entries(template.properties ?? {}).map(([key, property]) => [
                    key,
                    typeof property === 'string' ? substitute(property, value, index) : property,
                ])
            ),
        })),
        then: {
            warnings: table.then.warnings,
            persons: table.values.flatMap((value, index) =>
                table.then.persons.map((person) => ({
                    ...person,
                    distinct_ids: person.distinct_ids.map((id) => substitute(id, value, index)),
                }))
            ),
        },
    }
}

describe('identity-resolution contract (PostHog/sdk-specs)', () => {
    const testWithTeamIngester = createTestWithTeamIngester({}, async (infra) => {
        const stack = await personhogStack()
        stack.assertRunning()
        return new AnalyticsTestIngester({ ...infra.config, ...stack.config })
    })

    let clickhouse: Clickhouse

    beforeAll(async () => {
        clickhouse = Clickhouse.create()
        await ensureIngestionE2EInfraReady()
    })

    afterAll(() => {
        clickhouse.close()
    })

    it('runs the examples file that SOURCE.json records', () => {
        const source = parseJSON(readFileSync(path.join(FIXTURE_DIR, 'SOURCE.json'), 'utf8')) as {
            files: Record<string, string>
        }
        expect(createHash('sha256').update(examplesBytes).digest('hex')).toBe(source.files[EXAMPLES_FILE])
    })

    for (const contractCase of examples.cases) {
        testWithTeamIngester(
            `${contractCase.id}: ${contractCase.scenario}`,
            { pluginServerConfig: serverConfig(contractCase.config) },
            async (context) => {
                await replay(context, contractCase.given)
                const whenUuids = await replay(context, contractCase.when)
                await expectOutcome(context, clickhouse, whenUuids, contractCase.then)
            }
        )
    }

    // These fail until the SDK scenario sends events that produce the outcome it intends, and the case drops `intended`.
    for (const contractCase of examples.cases.filter((candidate) => candidate.intended)) {
        testWithTeamIngester(
            `${contractCase.id}: produces what the SDK scenario intends (${contractCase.mirrors?.scenario})`,
            { pluginServerConfig: serverConfig(contractCase.config) },
            async (context) => {
                await replay(context, contractCase.given)
                const whenUuids = await replay(context, contractCase.when)
                await expectOutcome(context, clickhouse, whenUuids, contractCase.intended!)
            }
        )
    }

    const { when: template, blocked, linkable } = examples.blocked_source_cases
    for (const table of [blocked, linkable]) {
        testWithTeamIngester(table.scenario, {}, async (context) => {
            const { when, then } = tableAsCase(template, table)
            const whenUuids = await replay(context, when)
            await expectOutcome(context, clickhouse, whenUuids, then)
        })
    }
})
