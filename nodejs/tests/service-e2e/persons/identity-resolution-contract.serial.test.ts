// Serial: the PersonHog stack binds fixed ports.
import { DateTime } from 'luxon'
import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'
import path from 'node:path'

import { defaultConfig } from '~/common/config/config'
import {
    KAFKA_EVENTS_JSON,
    KAFKA_EVENTS_PLUGIN_INGESTION_DLQ,
    KAFKA_INGESTION_WARNINGS,
} from '~/common/config/kafka-topics'
import { fetchDistinctIdValues } from '~/common/persons/repositories/test-helpers'
import { parseJSON } from '~/common/utils/json-parse'
import { AnalyticsTestIngester } from '~/tests/helpers/analytics-test-ingester'
import { waitForExpect } from '~/tests/helpers/expectations'
import {
    EventBuilder,
    IngestionTestConfig,
    TeamIngesterTestContext,
    createKafkaMessages,
    createTestWithTeamIngester,
} from '~/tests/helpers/ingestion-e2e'
import { KafkaTopicTail, ensureKafkaTopics, tailKafkaTopic } from '~/tests/helpers/kafka'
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

type Disposition = 'stored' | 'dropped' | 'dead_lettered'

interface ContractOutcome {
    persons: ContractPerson[]
    warnings: string[]
    when_events?: Exclude<Disposition, 'stored'>
}

interface ContractCase {
    id: string
    scenario: string
    config?: { merge_distinct_id_limit?: number }
    given: ContractEvent[]
    when: ContractEvent[]
    then: ContractOutcome
    mirrors?: { feature: string; scenario: string }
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

interface OutputTails {
    warnings: KafkaTopicTail
    stored: KafkaTopicTail
    deadLettered: KafkaTopicTail
}

// Opened on first use, not in a hook: jest-circus starts every `test.concurrent` body before any hook finishes.
let openedTails: Promise<OutputTails> | undefined
const outputTails = (): Promise<OutputTails> =>
    (openedTails ??= (async () => {
        const topics = [KAFKA_INGESTION_WARNINGS, KAFKA_EVENTS_JSON, KAFKA_EVENTS_PLUGIN_INGESTION_DLQ]
        await ensureKafkaTopics(topics)
        const [warnings, stored, deadLettered] = await Promise.all(topics.map((topic) => tailKafkaTopic(topic)))
        return { warnings, stored, deadLettered }
    })())

// The concurrent tests share one consumer per topic, and a consumer serves one read at a time.
let tailReads: Promise<unknown> = Promise.resolve()
function readOutputs(): Promise<Record<keyof OutputTails, Record<string, any>[]>> {
    const read = tailReads.then(async () => {
        const tails = await outputTails()
        const values = async (tail: KafkaTopicTail): Promise<Record<string, any>[]> =>
            (await tail.readToEnd()).map((message) => parseJSON(message.value!.toString()))
        return {
            warnings: await values(tails.warnings),
            stored: await values(tails.stored),
            deadLettered: await values(tails.deadLettered),
        }
    })
    tailReads = read.catch(() => undefined)
    return read
}

afterAll(async () => {
    const tails = await openedTails?.catch(() => undefined)
    await Promise.allSettled(Object.values(tails ?? {}).map((tail) => tail.close()))
    await (await startedStack)?.stop()
})

type Context = TeamIngesterTestContext<AnalyticsTestIngester>

function serverConfig(config: ContractCase['config']): Partial<IngestionTestConfig> {
    return config?.merge_distinct_id_limit === undefined
        ? {}
        : { PERSON_MERGE_MOVE_DISTINCT_ID_LIMIT: config.merge_distinct_id_limit }
}

/** One batch per event, because the contract defines an outcome for events processed in order. */
async function replay({ ingester, team, token }: Context, events: ContractEvent[]): Promise<string[]> {
    await outputTails()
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
        const { backgroundTask } = await ingester.handleKafkaBatch(createKafkaMessages([built], token))
        // The batch's warnings and events are on Kafka once this settles, which is what lets a later read prove an absence.
        await backgroundTask
    }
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

interface EventOutputs {
    warnings: string[]
    disposition: Disposition
}

async function observedOutputs(uuids: string[]): Promise<EventOutputs[]> {
    const outputs = await readOutputs()
    const uuidsOn = (messages: Record<string, any>[]): Set<string> => new Set(messages.map((message) => message.uuid))
    const stored = uuidsOn(outputs.stored)
    const deadLettered = uuidsOn(outputs.deadLettered)
    const warnings = outputs.warnings.map((warning) => ({
        type: warning.type as string,
        eventUuid: (typeof warning.details === 'string' ? parseJSON(warning.details) : warning.details)?.eventUuid,
    }))
    return uuids.map((uuid) => ({
        warnings: [...new Set(warnings.filter((warning) => warning.eventUuid === uuid).map(({ type }) => type))].sort(),
        disposition: stored.has(uuid) ? 'stored' : deadLettered.has(uuid) ? 'dead_lettered' : 'dropped',
    }))
}

/** `perEvent` holds each `when` event to the whole outcome; otherwise the events share it, as one case's events do. */
async function expectOutcome(
    context: Context,
    whenUuids: string[],
    outcome: ContractOutcome,
    perEvent = false
): Promise<void> {
    await waitForExpect(async () => {
        expect(await observedPersons(context)).toEqual(expectedPersons(outcome.persons))
    })

    const observed = await observedOutputs(whenUuids)
    const expectedWarnings = [...outcome.warnings].sort()
    if (perEvent) {
        expect(observed.map(({ warnings }) => warnings)).toEqual(whenUuids.map(() => expectedWarnings))
    } else {
        expect([...new Set(observed.flatMap(({ warnings }) => warnings))].sort()).toEqual(expectedWarnings)
    }
    expect(observed.map(({ disposition }) => disposition)).toEqual(whenUuids.map(() => outcome.when_events ?? 'stored'))
}

/** Every value of a table in one project, each with its own target so the persons of different values stay apart. */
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
                await expectOutcome(context, whenUuids, contractCase.then)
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
                await expectOutcome(context, whenUuids, contractCase.intended!)
            }
        )
    }

    const { when: template, blocked, linkable } = examples.blocked_source_cases
    for (const table of [blocked, linkable]) {
        testWithTeamIngester(table.scenario, {}, async (context) => {
            const { when, then } = tableAsCase(template, table)
            const whenUuids = await replay(context, when)
            await expectOutcome(context, whenUuids, then, true)
        })
    }
})
