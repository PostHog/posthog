import { existsSync, mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'

import { KAFKA_PERSON, KAFKA_PERSON_DISTINCT_ID, KAFKA_PERSON_MERGE_EVENTS } from '~/common/config/kafka-topics'
import { parseJSON } from '~/common/utils/json-parse'

import { assertTestDatabaseName } from './database-guard'
import { ensureKafkaTopics } from './kafka'
import { ServiceProcess } from './service-process'

const RUST_ROOT = path.resolve(__dirname, '../../../rust')
// Built binaries, not `cargo run`: nothing may compile under the test's clock.
const RUST_BIN_DIR = path.join(process.env.CARGO_TARGET_DIR ?? path.join(RUST_ROOT, 'target'), 'debug')
const HARNESS_BINARY = path.join(RUST_BIN_DIR, 'personhog-test-harness')
const ETCD_ENDPOINTS = process.env.PERSONHOG_E2E_ETCD_ENDPOINTS ?? 'http://localhost:2379'
// Its own prefix: a stack clears its prefix at start, which would take down any other harness run sharing it.
const ETCD_PREFIX = '/personhog-nodejs-tests/'
const READY_TIMEOUT_MS = 180_000
const STOP_GRACE_MS = 60_000
// A test file repeats a start failure once per test, so the message carries the end of the output only.
const OUTPUT_TAIL_CHARS = 6_000

export interface PersonhogTestStack {
    /** The store settings that point at this stack's router, which also proxies identity as it does in production. */
    config: { PERSONS_STORE_MODE: 'personhog'; PERSONHOG_ADDR: string; PERSONHOG_IDENTITY_ADDR: string }
    /** Throws with the harness's exit and last output when the stack has gone down. */
    assertRunning: () => void
    stop: () => Promise<void>
}

/**
 * Starts the PersonHog services on the persons test database's own tables. Person rows, distinct ids and
 * merge events reach the same Kafka topics Node produces them to.
 */
export async function startPersonhogTestStack(options: {
    personsDatabaseUrl: string
    kafkaHosts: string
}): Promise<PersonhogTestStack> {
    // The publisher takes every team's pending rows from this database and deletes them once sent.
    assertTestDatabaseName(new URL(options.personsDatabaseUrl).pathname.slice(1), 'personhog test stack')
    if (!existsSync(HARNESS_BINARY)) {
        throw new Error(`${HARNESS_BINARY} is missing; build the personhog services and personhog-test-harness first`)
    }
    await ensureKafkaTopics([KAFKA_PERSON, KAFKA_PERSON_DISTINCT_ID, KAFKA_PERSON_MERGE_EVENTS])

    const workDir = mkdtempSync(path.join(tmpdir(), 'personhog-test-stack-'))
    const readyFile = path.join(workDir, 'ready.json')
    const env = { ...process.env }
    delete env.NODE_OPTIONS
    const service = new ServiceProcess(
        'personhog-stack',
        HARNESS_BINARY,
        [
            'stack',
            '--publish',
            // One publisher produces the outbox in the order it was written; two can swap neighbouring rows.
            '--publishers',
            '1',
            '--publish-distinct-ids-topic',
            KAFKA_PERSON_DISTINCT_ID,
            '--publish-merge-events-topic',
            KAFKA_PERSON_MERGE_EVENTS,
            '--relay-output-topic',
            KAFKA_PERSON,
            '--bin-dir',
            RUST_BIN_DIR,
            '--pg-target-table',
            'posthog_person',
            '--persons-db-url',
            options.personsDatabaseUrl,
            '--kafka-hosts',
            options.kafkaHosts,
            '--etcd-endpoints',
            ETCD_ENDPOINTS,
            '--etcd-prefix',
            ETCD_PREFIX,
            '--ready-file',
            readyFile,
        ],
        { cwd: RUST_ROOT, env }
    )
    const stop = async (): Promise<void> => {
        await service.stop(STOP_GRACE_MS)
        rmSync(workDir, { recursive: true, force: true })
    }

    const deadline = Date.now() + READY_TIMEOUT_MS
    while (!existsSync(readyFile)) {
        const exit = await service.waitForExit(250).catch(() => null)
        if (exit) {
            rmSync(workDir, { recursive: true, force: true })
            throw new Error(
                `personhog stack exited before it was ready (${exit.exitCode ?? exit.signal}):\n${exit.output.slice(-OUTPUT_TAIL_CHARS)}`
            )
        }
        if (Date.now() > deadline) {
            const output = service.getOutput()
            await stop()
            throw new Error(
                `personhog stack not ready within ${READY_TIMEOUT_MS}ms:\n${output.slice(-OUTPUT_TAIL_CHARS)}`
            )
        }
    }
    const ready = parseJSON(readFileSync(readyFile, 'utf8')) as { router_addr: string }
    return {
        config: {
            PERSONS_STORE_MODE: 'personhog',
            PERSONHOG_ADDR: ready.router_addr,
            PERSONHOG_IDENTITY_ADDR: ready.router_addr,
        },
        assertRunning: () => {
            const exit = service.exitInfo()
            if (exit) {
                throw new Error(
                    `personhog stack exited (${exit.exitCode ?? exit.signal}):\n${exit.output.slice(-OUTPUT_TAIL_CHARS)}`
                )
            }
        },
        stop,
    }
}
