import { SESv2Client, SendEmailCommand } from '@aws-sdk/client-sesv2'
import childProcess, { ChildProcess, SpawnOptions, spawn } from 'child_process'
import { EventEmitter, once } from 'events'
import { existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, symlinkSync, writeFileSync } from 'fs'
import http from 'http'
import Redis from 'ioredis'
import net from 'net'
import os from 'os'
import path from 'path'
import { Client } from 'pg'
import { setTimeout as nextTimers } from 'timers/promises'
import { promisify } from 'util'

import { getDefaultCdpConfig } from '~/cdp/config'
import { RateLimiterService } from '~/cdp/services/rate-limiter/rate-limiter.service'
import { PluginServerMode } from '~/common/config'
import { defaultConfig, overrideConfigWithEnv } from '~/common/config/config'
import { RedisClient, RedisClientPipeline, RedisV2 } from '~/common/redis/redis-v2'
import { parseJSON } from '~/common/utils/json-parse'
import { internalFetch } from '~/common/utils/request'
import { waitForExpect } from '~/tests/helpers/expectations'
import { isPortFree } from '~/tests/helpers/service-process'

import { CdpRole } from '../cards'
import { Environment, ROLE_COMMAND, createEnvironment, proxiesOf } from './environment'
import { nameOf } from './identity'
import { startProbeProcess } from './probe-process'
import * as processes from './processes'
import {
    ProcEntry,
    holdRunLock,
    lockAddress,
    planCleanup,
    processState,
    readProcs,
    strangerConflict,
    terminate,
} from './processes'
import {
    MODES_WITHOUT_A_ROLE,
    ROLE_PORTS,
    Role,
    configHashOf,
    consumerGroupsOf,
    fetchRetriesOf,
    intakeTopicsOf,
    roleSpecs,
    secretsOf,
} from './roles'
import {
    RESIDENT_TEAMS_FROM,
    SES_RATE_LIMIT_KEY,
    STACK,
    cyclotronUrlOf,
    forgetSesBucket,
    lagOf,
    membersOf,
    pingRedis,
    postgresServersOf,
    scratchSchema,
    seekFailures,
    terminateRoleConnections,
    topicCreateFailures,
    withPostgres,
    writerUrlOf,
} from './stack'
import { createSupervisor } from './supervisor'

const SELF = 100
const REPO = '/work/posthog'
const NODEJS = `${REPO}/nodejs`
const STATE_DIR = '/home/dev/.cache/posthog-scenarios'
const NEVER_ABORTED = new AbortController().signal
const EDGE = { url: 'http://127.0.0.1:4566', caCertPath: `${STATE_DIR}/edge-ca/ca.pem` }
const MARKED_ENV = ['PATH=/usr/bin', `SCENARIO_RUNNER=${STATE_DIR}`]
const PLAIN_ENV = ['PATH=/usr/bin']
const OTHER_CHECKOUT = '/work/posthog-other/nodejs'
const OTHER_MARKED_ENV = ['PATH=/usr/bin', 'SCENARIO_RUNNER=/home/other/.cache/posthog-scenarios']
const modeEnv = (mode: string): string[] => [...PLAIN_ENV, `PLUGIN_SERVER_MODE=${mode}`]
const NODEJS_DIR = path.resolve(__dirname, '..', '..', '..')

const proc = (
    pid: number,
    pgid: number,
    cmdline: string,
    environ: string[] | null,
    cwd: string | null = NODEJS
): ProcEntry => ({
    pid,
    pgid,
    cmdline,
    cwd,
    environ,
})

const runner = proc(SELF, SELF, 'node scenarios run smoke', PLAIN_ENV)

const writeFake = (file: string, body: string): void => {
    writeFileSync(file, `#!${process.execPath}\n${body}`, { mode: 0o755 })
}

const sendThrough = async (edgeUrl: string, configurationSetName?: string): Promise<string> => {
    const ses = new SESv2Client({
        endpoint: edgeUrl,
        region: 'us-east-1',
        credentials: { accessKeyId: 'edge', secretAccessKey: 'edge' },
        maxAttempts: 1,
    })
    try {
        await ses.send(
            new SendEmailCommand({
                FromEmailAddress: 'flows@www.example.com',
                Destination: { ToAddresses: ['run-1-1@www.example.com'] },
                Content: { Simple: { Subject: { Data: 'Hello' }, Body: { Text: { Data: 'Hello there' } } } },
                ConfigurationSetName: configurationSetName,
            })
        )
        return 'sent'
    } catch (error) {
        return (error as Error).name
    } finally {
        ses.destroy()
    }
}

const sesLimiterOn = ({
    host,
    port,
}: {
    host: string
    port: number
}): { limiter: RateLimiterService; close: () => Promise<void> } => {
    const client = new Redis({ host, port, lazyConnect: true, maxRetriesPerRequest: 0 })
    const valkey: RedisV2 = {
        useClient: async (_options, use) => await use(client as unknown as RedisClient),
        usePipeline: async (_options, build) => {
            const pipeline = client.pipeline()
            build(pipeline as unknown as RedisClientPipeline)
            return await pipeline.exec()
        },
    }
    return {
        limiter: new RateLimiterService(valkey, { name: 'scenario-reset' }),
        close: async () => {
            await client.quit()
        },
    }
}

describe('scenario environment', () => {
    describe('planCleanup', () => {
        it.each<[string, ProcEntry[], { groups: number[]; pids: number[]; strangers: number[] }]>([
            [
                'a marked role group is a leftover, killed as a group',
                [
                    proc(200, 200, 'sh node_modules/.bin/tsx src/index.ts', MARKED_ENV),
                    proc(201, 200, 'node src/index.ts', MARKED_ENV),
                ],
                { groups: [200], pids: [], strangers: [] },
            ],
            [
                'a role group another runner marked for its own state dir, from another checkout, is a stranger and survives',
                [
                    proc(210, 210, 'sh node_modules/.bin/tsx src/index.ts', OTHER_MARKED_ENV, OTHER_CHECKOUT),
                    proc(211, 210, 'node src/index.ts', OTHER_MARKED_ENV, OTHER_CHECKOUT),
                ],
                { groups: [], pids: [], strangers: [210, 211] },
            ],
            [
                'an unmarked combined posthog-node started by path from anywhere is a stranger',
                [proc(300, 300, `bash ${REPO}/bin/posthog-node`, PLAIN_ENV, '/home/dev')],
                { groups: [], pids: [], strangers: [300] },
            ],
            [
                'an unmarked combined posthog-node started from the repo, after it moves into nodejs, is a stranger',
                [proc(301, 301, 'bash ./bin/posthog-node', PLAIN_ENV, NODEJS)],
                { groups: [], pids: [], strangers: [301] },
            ],
            [
                'an unmarked combined tsx src/index.ts in the nodejs dir is a stranger',
                [proc(310, 310, `node ${NODEJS}/node_modules/.bin/tsx watch src/index.ts`, PLAIN_ENV)],
                { groups: [], pids: [], strangers: [310] },
            ],
            [
                'an unmarked CDP-mode process is a stranger',
                [proc(311, 311, 'node tsx src/index.ts', modeEnv('cdp-processed-events'))],
                { groups: [], pids: [], strangers: [311] },
            ],
            [
                'an unmarked local-cdp process is a stranger',
                [proc(315, 315, 'node tsx src/index.ts', modeEnv('local-cdp'))],
                { groups: [], pids: [], strangers: [315] },
            ],
            [
                'an unmarked CDP mode outside the scenario roles is a stranger',
                [proc(316, 316, 'node tsx src/index.ts', modeEnv('cdp-cyclotron-worker'))],
                { groups: [], pids: [], strangers: [316] },
            ],
            [
                'an unmarked process whose capability groups include CDP is a stranger',
                [proc(317, 317, 'node tsx src/index.ts', [...PLAIN_ENV, 'NODEJS_CAPABILITY_GROUPS=cdp_workflows'])],
                { groups: [], pids: [], strangers: [317] },
            ],
            [
                'an unmarked process that only runs the feature flags group is not a stranger',
                [proc(318, 318, 'node tsx src/index.ts', [...PLAIN_ENV, 'NODEJS_CAPABILITY_GROUPS=feature_flags'])],
                { groups: [], pids: [], strangers: [] },
            ],
            [
                'an unmarked node that tsx re-execs with its loaders on src/index.ts is a stranger',
                [
                    proc(
                        319,
                        319,
                        `/opt/node/bin/node --require ${REPO}/node_modules/tsx/dist/preflight.cjs --import file://${REPO}/node_modules/tsx/dist/loader.mjs src/index.ts`,
                        PLAIN_ENV
                    ),
                ],
                { groups: [], pids: [], strangers: [319] },
            ],
            [
                'an unmarked tsx watcher launched through its pnpm shim is a stranger',
                [proc(322, 322, `node ${NODEJS}/node_modules/.bin/../tsx/dist/cli.mjs watch src/index.ts`, PLAIN_ENV)],
                { groups: [], pids: [], strangers: [322] },
            ],
            [
                'an unmarked node whose options take separate values before the entry point is a stranger',
                [
                    proc(323, 323, 'node --title cdp dist/index.js', PLAIN_ENV),
                    proc(324, 324, 'node --env-file ../.env dist/index.js', PLAIN_ENV),
                    proc(325, 325, 'node --inspect-port 9230 --import tsx src/index.ts', PLAIN_ENV),
                    proc(
                        326,
                        326,
                        'node --max-old-space-size 4096 --redirect-warnings /tmp/cdp.log dist/index.js',
                        PLAIN_ENV
                    ),
                    proc(327, 327, 'tsx --tsconfig tsconfig.json src/index.ts', PLAIN_ENV),
                    proc(328, 328, 'tsx watch --include src src/index.ts', PLAIN_ENV),
                    proc(329, 329, 'tsx watch --ignore **/*.test.ts src/index.ts', PLAIN_ENV),
                    proc(330, 330, 'tsx watch --exclude src/generated.ts src/index.ts', PLAIN_ENV),
                ],
                { groups: [], pids: [], strangers: [323, 324, 325, 326, 327, 328, 329, 330] },
            ],
            [
                'an unmarked node whose short options only resemble inline code is a stranger',
                [
                    proc(331, 331, 'node -rperf_hooks --import tsx src/index.ts', PLAIN_ENV),
                    proc(332, 332, 'node -prof dist/index.js', PLAIN_ENV),
                ],
                { groups: [], pids: [], strangers: [331, 332] },
            ],
            [
                'an editor open on the entry point in the nodejs dir is not a stranger',
                [proc(350, 350, 'vim src/index.ts', PLAIN_ENV), proc(351, 351, 'less ../bin/posthog-node', PLAIN_ENV)],
                { groups: [], pids: [], strangers: [] },
            ],
            [
                'a shell command that only names the entry point is not a stranger',
                [proc(352, 352, 'bash -c vim src/index.ts', PLAIN_ENV)],
                { groups: [], pids: [], strangers: [] },
            ],
            [
                'a node or tsx script or inline code that takes the entry point as an argument is not a stranger',
                [
                    proc(353, 353, 'node node_modules/typescript/bin/tsc src/index.ts', PLAIN_ENV),
                    proc(
                        354,
                        354,
                        `node ${NODEJS}/node_modules/.bin/tsx watch scripts/lint.ts src/index.ts`,
                        PLAIN_ENV
                    ),
                    proc(355, 355, 'tsx scripts/lint.tsx src/index.ts', PLAIN_ENV),
                    proc(356, 356, 'node -e require("fs").watch(process.argv[1],()=>{}) src/index.ts', PLAIN_ENV),
                    proc(357, 357, 'node --print 1 src/index.ts', PLAIN_ENV),
                    proc(359, 359, 'node --eval=require("fs").watch(process.argv[1],()=>{}) src/index.ts', PLAIN_ENV),
                    proc(360, 360, 'node -pe process.argv[1] src/index.ts', PLAIN_ENV),
                    proc(
                        358,
                        358,
                        'node --max-old-space-size=4096 node_modules/typescript/bin/tsc src/index.ts',
                        PLAIN_ENV
                    ),
                ],
                { groups: [], pids: [], strangers: [] },
            ],
            [
                "the workflows stack's push-api posthog-node is not a stranger",
                [proc(312, 312, 'bash ./bin/posthog-node', modeEnv('push-api'), NODEJS)],
                { groups: [], pids: [], strangers: [] },
            ],
            [
                "the workflows stack's ingestion process is not a stranger",
                [proc(313, 313, 'node tsx watch src/index.ts', modeEnv('ingestion-v2'))],
                { groups: [], pids: [], strangers: [] },
            ],
            [
                "another project's tsx src/index.ts is not a stranger",
                [proc(314, 314, 'node tsx src/index.ts', PLAIN_ENV, '/work/other-app')],
                { groups: [], pids: [], strangers: [] },
            ],
            [
                "another user's process on this checkout's entry point, whose cwd and environ are unreadable, is a stranger",
                [proc(320, 320, `node ${NODEJS}/src/index.ts`, null, null)],
                { groups: [], pids: [], strangers: [320] },
            ],
            [
                "another user's process on a relative entry point, whose cwd and environ are unreadable, is ignored",
                [proc(321, 321, 'node dist/index.js', null, null)],
                { groups: [], pids: [], strangers: [] },
            ],
            [
                'an unreadable environ on anything else is ignored',
                [proc(330, 330, 'postgres: checkpointer', null, '/var/lib/postgresql')],
                { groups: [], pids: [], strangers: [] },
            ],
            [
                'an unrelated unmarked process is ignored',
                [proc(340, 340, 'node server.js', PLAIN_ENV)],
                { groups: [], pids: [], strangers: [] },
            ],
            [
                'a marked process in a group with an unmarked one is killed alone',
                [proc(400, 400, 'bash', PLAIN_ENV), proc(401, 400, 'node src/index.ts', MARKED_ENV)],
                { groups: [], pids: [401], strangers: [] },
            ],
            [
                "a marked process in the runner's own group is killed alone",
                [proc(500, SELF, 'node -e leftover', MARKED_ENV)],
                { groups: [], pids: [500], strangers: [] },
            ],
        ])('%s', (_name, entries, expected) => {
            const plan = planCleanup([runner, ...entries], SELF, NODEJS, STATE_DIR)

            expect({ ...plan, strangers: plan.strangers.map((entry) => entry.pid) }).toEqual(expected)
        })

        it('never targets the runner itself, even when it carries the marker', () => {
            const plan = planCleanup(
                [proc(SELF, SELF, 'node scenarios run smoke', MARKED_ENV)],
                SELF,
                NODEJS,
                STATE_DIR
            )

            expect(plan).toEqual({ groups: [], pids: [], strangers: [] })
        })
    })

    it('names the stop command for every stranger', async () => {
        const error = await strangerConflict([
            proc(41, 41, 'bash ./bin/posthog-node', PLAIN_ENV, REPO),
            proc(42, 41, 'node src/index.ts', PLAIN_ENV),
        ])

        expect(error).toMatchObject({ exitCode: 2 })
        expect(error.message).toContain('Run `kill 41 42`, then run the scenario again.')
    })

    describe('roleSpecs', () => {
        const base = {
            PATH: '/usr/bin',
            AWS_PROFILE: 'prod-admin',
            HTTP_SERVER_PORT: '6738',
            EXTERNAL_REQUEST_PROXY_TEAMS: '2',
        }
        const specs = roleSpecs(base, EDGE, secretsOf({}), STATE_DIR)

        const POSTHOG = 'postgres://posthog:posthog@localhost:5432/posthog'

        it.each<[string, Record<string, string>, string[]]>([
            [
                'one server when Cyclotron shares it',
                { CYCLOTRON_NODE_DATABASE_URL: 'postgres://posthog:posthog@localhost:5432/cyclotron' },
                [POSTHOG],
            ],
            [
                'one server when Cyclotron spells the same server another way',
                { CYCLOTRON_NODE_DATABASE_URL: 'postgres://posthog:posthog@127.0.0.1/cyclotron' },
                [POSTHOG],
            ],
            [
                'one server when a setting holds the word postgres rather than a URL',
                { POSTHOG_DB_USER: 'postgres' },
                [POSTHOG],
            ],
            [
                'both servers when a profile moves Cyclotron to another',
                { CYCLOTRON_NODE_DATABASE_URL: 'postgres://posthog:posthog@cyclotron.example.com:5432/cyclotron' },
                [POSTHOG, 'postgres://posthog:posthog@cyclotron.example.com:5432/cyclotron'],
            ],
            [
                'both servers when a profile moves the read replica to another',
                { DATABASE_READONLY_URL: 'postgres://posthog:posthog@replica.example.com:5432/posthog' },
                [POSTHOG, 'postgres://posthog:posthog@replica.example.com:5432/posthog'],
            ],
            [
                'one server when a setting no role reads holds a Postgres URL',
                { PROFILE_NOTES_URL: 'postgres://posthog:posthog@shared.example.com:5432/notes' },
                [POSTHOG],
            ],
            [
                'both servers when settings build the primary on another host',
                {
                    DATABASE_URL: '',
                    POSTHOG_DB_NAME: 'posthog',
                    POSTHOG_DB_USER: 'posthog',
                    POSTHOG_DB_PASSWORD: 'posthog',
                    POSTHOG_POSTGRES_HOST: 'primary.example.com',
                    POSTHOG_POSTGRES_PORT: '5432',
                },
                [POSTHOG, 'postgres://posthog:posthog@primary.example.com:5432/posthog'],
            ],
        ])('lists the Postgres servers the roles reach: %s', (_story, settings, servers) => {
            const [spec] = roleSpecs(base, EDGE, secretsOf({}), STATE_DIR, settings)

            expect(postgresServersOf(spec, POSTHOG)).toEqual(servers)
        })

        it("lists the database behind the edge's proxy, not the proxy, for a role that reaches Cyclotron through it", () => {
            const cyclotron = 'postgres://posthog:posthog@localhost:5432/cyclotron_node'
            const [spec] = roleSpecs(
                base,
                EDGE,
                secretsOf({}),
                STATE_DIR,
                {},
                undefined,
                {},
                {
                    cyclotron: {
                        urls: { [cyclotron]: 'postgres://posthog:posthog@127.0.0.1:7001/cyclotron_node' },
                        fallback: cyclotron,
                    },
                }
            )

            expect(postgresServersOf(spec, POSTHOG)).toEqual([POSTHOG])
        })

        const hogflowWorker = (settings: Record<string, string>) =>
            roleSpecs(base, EDGE, secretsOf({}), STATE_DIR, settings).find(
                ({ role }) => role === 'cdp-cyclotron-worker-hogflow'
            )!

        it.each<[string, Record<string, string>, number]>([
            ['the default', {}, 3],
            ['a profile setting', { CDP_FETCH_RETRIES: '5' }, 5],
            ['a setting the worker cannot parse, as the worker keeps its default', { CDP_FETCH_RETRIES: 'many' }, 3],
        ])('reads the fetch retries of the hogflow worker from %s', (_story, settings, retries) => {
            expect(fetchRetriesOf(hogflowWorker(settings))).toBe(retries)
        })

        it('refuses fetch retries that never run out', () => {
            expect(() => fetchRetriesOf(hogflowWorker({ CDP_FETCH_RETRIES: 'Infinity' }))).toThrow(
                'CDP_FETCH_RETRIES Infinity is not a number of retries'
            )
        })

        it('configures sealed state and the intake dead-letter check, as production does', () => {
            const cdpApi = overrideConfigWithEnv(
                getDefaultCdpConfig(),
                specs.find(({ role }) => role === 'cdp-api')!.env
            )

            expect({
                sealed: Boolean(cdpApi.CDP_SEALED_STATE_KEYS),
                parksUnreadableRuns: specs
                    .filter(({ role }) => role.startsWith('cdp-intake-'))
                    .map(({ env }) => overrideConfigWithEnv(getDefaultCdpConfig(), env).CDP_DLQ_ENABLED),
            }).toEqual({ sealed: true, parksUnreadableRuns: [true, true] })
        })

        it('runs a role for every CDP plugin server mode, or names why the scenarios leave it out', () => {
            const cdpModes: string[] = Object.values(PluginServerMode).filter((mode) => mode.startsWith('cdp-'))
            const roles: string[] = [...CdpRole.options]
            const excluded = Object.keys(MODES_WITHOUT_A_ROLE)

            expect({
                unscenarioed: cdpModes.filter((mode) => !roles.includes(mode) && !excluded.includes(mode)),
                excludedYetRun: excluded.filter((mode) => roles.includes(mode)),
                rolesWithoutAMode: roles.filter((role) => !cdpModes.includes(role)),
            }).toEqual({ unscenarioed: [], excludedYetRun: [], rolesWithoutAMode: [] })
        })

        it('gives every role its own port, cdp-api the one Django calls', () => {
            const ports = Object.fromEntries(specs.map((spec) => [spec.role, spec.env.HTTP_SERVER_PORT]))

            expect(Object.keys(ports).sort()).toEqual([...CdpRole.options].sort())
            expect(new Set(Object.values(ports)).size).toBe(CdpRole.options.length)
            expect(ports['cdp-api']).toBe('6738')
        })

        it("runs each replica a profile asks for on its own port under its role's connection name, replica 0 on the role's port", () => {
            const replicated = roleSpecs(base, EDGE, secretsOf({}), STATE_DIR, {}, undefined, {
                'cdp-cyclotron-worker-hogflow': 3,
                'cdp-processed-events': 2,
            })
            const identities = replicated.map(({ role, replica, port, env }) => ({
                role,
                replica,
                port,
                listens: env.HTTP_SERVER_PORT,
                connects: env.PGAPPNAME,
            }))

            expect(identities.filter(({ replica }) => replica === 0)).toEqual(
                specs.map(({ role, env }) => ({
                    role,
                    replica: 0,
                    port: Number(env.HTTP_SERVER_PORT),
                    listens: env.HTTP_SERVER_PORT,
                    connects: env.PGAPPNAME,
                }))
            )
            expect(identities.filter(({ replica }) => replica > 0)).toEqual([
                {
                    role: 'cdp-processed-events',
                    replica: 1,
                    port: 6860,
                    listens: '6860',
                    connects: 'scenario-cdp-processed-events',
                },
                {
                    role: 'cdp-cyclotron-worker-hogflow',
                    replica: 1,
                    port: 6861,
                    listens: '6861',
                    connects: 'scenario-cdp-cyclotron-worker-hogflow',
                },
                {
                    role: 'cdp-cyclotron-worker-hogflow',
                    replica: 2,
                    port: 6961,
                    listens: '6961',
                    connects: 'scenario-cdp-cyclotron-worker-hogflow',
                },
            ])
            expect(consumerGroupsOf(replicated)).toEqual(consumerGroupsOf(specs))
        })

        it('splits the role processes evenly across the poolers the host names, spreading a role over them', () => {
            const poolers = ['postgres://a@127.0.0.1:6432/cyclotron_node', 'postgres://a@127.0.0.1:6433/cyclotron_node']
            const writer = 'postgres://posthog:posthog@localhost:5432/cyclotron_writer'
            const pooled = { ...base, SCENARIO_POOLER_URLS: poolers.join(','), SCENARIO_WRITER_URL: writer }
            const split = roleSpecs(
                pooled,
                EDGE,
                secretsOf({}),
                STATE_DIR,
                { CYCLOTRON_NODE_DATABASE_URL: writer },
                undefined,
                { 'cdp-cyclotron-worker-hogflow': 2 }
            )
            const shares = poolers.map((url) => split.filter(({ env }) => env.CYCLOTRON_NODE_DATABASE_URL === url))

            expect(shares.map((share) => share.length)).toEqual([5, 4])
            expect(
                shares.map((share) => share.filter(({ role }) => role === 'cdp-cyclotron-worker-hogflow').length)
            ).toEqual([1, 1])
            expect(split.filter(({ env }) => 'SCENARIO_POOLER_URLS' in env || 'SCENARIO_WRITER_URL' in env)).toEqual([])
        })

        it.each([
            ['the host names', { SCENARIO_WRITER_URL: 'postgres://a@writer.example.com:5432/cyclotron_node' }, {}],
            [
                "a cloud run's host names",
                {
                    SCENARIO_RUN_MANIFEST: '/opt/scenario/input/manifest.json',
                    SCENARIO_WRITER_URL: 'postgres://a@writer.example.com:5432/cyclotron_node',
                    CYCLOTRON_NODE_DATABASE_URL: 'postgres://a@127.0.0.1:5432/cyclotron_node',
                },
                { CYCLOTRON_NODE_DATABASE_URL: 'postgres://a@profile.example.com:5432/cyclotron_node' },
            ],
            [
                'the profile sets',
                {},
                { CYCLOTRON_NODE_DATABASE_URL: 'postgres://a@writer.example.com:5432/cyclotron_node' },
            ],
        ])('probes the writer %s itself, past the poolers the roles reach it through', (_, env, settings) => {
            const pooled = { ...base, SCENARIO_POOLER_URLS: 'postgres://a@127.0.0.1:6432/cyclotron_node', ...env }

            expect(writerUrlOf(pooled, settings)).toBe('postgres://a@writer.example.com:5432/cyclotron_node')
        })

        const POOLERS = ['postgres://a@127.0.0.1:6432/cyclotron_node', 'postgres://a@127.0.0.1:6433/cyclotron_node']
        const SECOND = 'postgres://a@127.0.0.1:5432/cyclotron_second'
        const proxyFor = (database: string): string => `postgres://a@127.0.0.1:7000/proxy-for-${database}`
        const routed = (env: NodeJS.ProcessEnv, settings: Record<string, string>) => {
            const args = [{ ...base, ...env }, EDGE, secretsOf({}), STATE_DIR, settings, undefined, {}] as const
            const direct = roleSpecs(...args)
            return {
                direct,
                through: (proxies: Record<string, string>) =>
                    roleSpecs(...args, { cyclotron: { urls: proxies, fallback: POOLERS[0] } }),
            }
        }

        it.each<[string, NodeJS.ProcessEnv, Record<string, string>, (index: number) => string]>([
            ['each pooler', { SCENARIO_POOLER_URLS: POOLERS.join(',') }, {}, (index) => POOLERS[index % 2]],
            ['the database a profile names', {}, { CYCLOTRON_NODE_DATABASE_URL: SECOND }, () => SECOND],
        ])(
            "reaches %s through the edge's proxy for it, while the runner reads that database itself",
            async (_story, env, settings, databaseOf) => {
                const { direct, through } = routed(env, settings)
                const specs = through(await proxiesOf((database) => Promise.resolve(proxyFor(database)), direct))

                expect(specs.map((spec) => [spec.env.CYCLOTRON_NODE_DATABASE_URL, cyclotronUrlOf(spec)])).toEqual(
                    specs.map((_, index) => [proxyFor(databaseOf(index)), databaseOf(index)])
                )
            }
        )

        it("sends only the events consumer's reads through the edge's read proxy, while the runner reads the database behind it", () => {
            const reader = 'postgres://a@127.0.0.1:7001/reader-proxy'
            const upstream = 'postgres://a@127.0.0.1:5433/posthog'
            const specs = roleSpecs(
                base,
                EDGE,
                secretsOf({}),
                STATE_DIR,
                {},
                undefined,
                {},
                {
                    reader: { proxy: reader, upstream },
                }
            )
            const consumer = specs.find(({ role }) => role === 'cdp-processed-events')!

            expect(specs.filter(({ env }) => env.DATABASE_READONLY_URL === reader).map(({ role }) => role)).toEqual([
                'cdp-processed-events',
            ])
            const servers = postgresServersOf(consumer, POSTHOG)
            expect(servers).toContain(upstream)
            expect(servers).not.toContain(reader)
        })

        it('refuses to route a role to a database the edge has no proxy for', () => {
            const { through } = routed({}, { CYCLOTRON_NODE_DATABASE_URL: SECOND })

            expect(() => through({ [POOLERS[0]]: proxyFor(POOLERS[0]) })).toThrow(
                'the edge has no Postgres proxy for the Cyclotron database the profile names'
            )
        })

        it.each(CdpRole.options)(
            'runs %s as itself in dev, marked, against the edge and its proxy for every team, without AWS_PROFILE',
            (role) => {
                const { env } = specs.find((spec) => spec.role === role)!

                expect(env).not.toHaveProperty('AWS_PROFILE')
                expect(env).not.toHaveProperty('EXTERNAL_REQUEST_PROXY_TEAMS')
                expect(env).toMatchObject({
                    PATH: '/usr/bin',
                    NODE_ENV: 'dev',
                    PLUGIN_SERVER_MODE: role,
                    SES_ENDPOINT: EDGE.url,
                    HTTPS_PROXY: EDGE.url,
                    NODE_EXTRA_CA_CERTS: EDGE.caCertPath,
                    SCENARIO_RUNNER: STATE_DIR,
                })
            }
        )

        it('lets profile settings override the role environment but not how the runner wires a role', () => {
            const settings = {
                SES_REGION: 'eu-west-1',
                CDP_WATCHER_HOG_COST_TIMING_UPPER_MS: '900',
                SES_ENDPOINT: 'http://elsewhere',
                HTTPS_PROXY: 'http://elsewhere',
                NODE_EXTRA_CA_CERTS: '/elsewhere/ca.pem',
                EXTERNAL_REQUEST_PROXY_TEAMS: '*:0.5',
                PERSONHOG_ADDR: '127.0.0.1:1',
                SES_RATE_LIMITER_VALKEY_HOST: 'elsewhere',
                SES_RATE_LIMITER_VALKEY_PORT: '6379',
                ENCRYPTION_SALT_KEYS: 'profile-key',
                WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET: 'profile-jwt',
                PLUGIN_SERVER_MODE: 'ingestion-v2',
                HTTP_SERVER_PORT: '1',
                PGAPPNAME: 'other',
                SCENARIO_RUNNER: '0',
                KAFKA_CONSUMER_GROUP_ID: 'scenario-events',
            }
            const [spec] = roleSpecs(base, EDGE, secretsOf({}), STATE_DIR, settings)

            expect(spec.env).not.toHaveProperty('KAFKA_CONSUMER_GROUP_ID')
            expect(spec.env).not.toHaveProperty('EXTERNAL_REQUEST_PROXY_TEAMS')
            expect(spec.env).toMatchObject({
                SES_REGION: 'eu-west-1',
                CDP_WATCHER_HOG_COST_TIMING_UPPER_MS: '900',
                SES_ENDPOINT: EDGE.url,
                HTTPS_PROXY: EDGE.url,
                NODE_EXTRA_CA_CERTS: EDGE.caCertPath,
                PERSONHOG_ADDR: '127.0.0.1:50052',
                SES_RATE_LIMITER_VALKEY_HOST: '127.0.0.1',
                SES_RATE_LIMITER_VALKEY_PORT: '6390',
                ENCRYPTION_SALT_KEYS: '00beef0000beef0000beef0000beef00',
                WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET: 'local-dev-workflows-transactional-email-jwt',
                PLUGIN_SERVER_MODE: spec.role,
                HTTP_SERVER_PORT: String(ROLE_PORTS[spec.role]),
                PGAPPNAME: `scenario-${spec.role}`,
                SCENARIO_RUNNER: STATE_DIR,
            })
        })

        it.each([
            ['KAFKA_CONSUMER_GROUP_ID', 'so the events role joins the group a reset moves', 'dev-group'],
            [
                'CDP_RATE_LIMITER_REFILL_RATE',
                "since a setting the loader's rate check reads comes from the profile or the server default only",
                '1000',
            ],
            [
                'CDP_SES_RATE_LIMIT_REFILL_PER_SECOND',
                "since a setting the loader's SES check reads comes from the profile or the server default only",
                '1000',
            ],
            [
                'CDP_SES_RATE_LIMIT_CAPACITY',
                "since a setting the loader's SES check reads comes from the profile or the server default only",
                '1000',
            ],
            [
                'CONSUMER_BATCH_SIZE',
                "since a setting the loader's SES check reads comes from the profile or the server default only",
                '10',
            ],
            ...[
                'CDP_INTAKE_DLQ_DRAIN',
                'CDP_INTAKE_TRANSACTIONAL_EMAIL_TOPIC',
                'CDP_INTAKE_WORKFLOW_WEBHOOK_TOPIC',
            ].map((name): [string, string, string] => [
                name,
                "since the loader's intake check refuses it in a profile, and convergence cannot judge it",
                'true',
            ]),
        ])('drops an inherited %s, %s', (name, _reason, value) => {
            const specs = roleSpecs({ [name]: value }, { url: 'http://edge' }, secretsOf({}), STATE_DIR)

            expect(specs.filter(({ env }) => name in env)).toEqual([])
        })

        it('drops CDP_LINK_SIGNING_KEYS from the shell and the profile, so links sign with the salt keys the SES edge verifies with', () => {
            const specs = roleSpecs(
                { CDP_LINK_SIGNING_KEYS: 'shell-key' },
                { url: 'http://edge' },
                secretsOf({}),
                STATE_DIR,
                {
                    CDP_LINK_SIGNING_KEYS: 'profile-key',
                }
            )

            expect(specs.filter(({ env }) => 'CDP_LINK_SIGNING_KEYS' in env)).toEqual([])
        })

        it("shares the runner's secrets with the roles", () => {
            const [spec] = roleSpecs(
                {},
                { url: 'http://edge' },
                secretsOf({ ENCRYPTION_SALT_KEYS: 'run-key', WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET: 'run-jwt' }),
                STATE_DIR
            )

            expect(spec.env).toMatchObject({
                ENCRYPTION_SALT_KEYS: 'run-key',
                WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET: 'run-jwt',
            })
        })

        const MACHINE = { PATH: '/usr/bin', HOME: '/home/a' }
        const hashOf = (machine: Record<string, string>, stateDir: string, settings = {}): string =>
            configHashOf(roleSpecs(machine, EDGE, secretsOf({}), stateDir, settings))
        const withSetting = (settings: Record<string, string>): string => hashOf(MACHINE, STATE_DIR, settings)

        it('hashes the server config the roles start with, apart from the machine around them', () => {
            const here = hashOf(MACHINE, STATE_DIR)
            const database = withSetting({ DATABASE_URL: 'postgres://posthog:one@cluster-a:5432/posthog' })

            expect({
                elsewhere: hashOf({ PATH: '/opt/bin', HOME: '/home/b' }, '/other-state'),
                settings: withSetting({ CDP_WATCHER_HOG_COST_TIMING: '7' }),
                inherited: hashOf({ ...MACHINE, CDP_WATCHER_HOG_COST_TIMING_UPPER_MS: '9' }, STATE_DIR),
                processEnv: hashOf({ ...MACHINE, HOG_BYTECODE_CACHE_REWRITE: '1' }, STATE_DIR),
                databaseEmptied: withSetting({ DATABASE_URL: '' }),
                certificate: withSetting({ KAFKA_CLIENT_CERT_KEY_B64: 'bm90LWEta2V5' }),
                sealingOff: hashOf({ ...MACHINE, CDP_SEALED_STATE_KEYS: '' }, STATE_DIR),
                sealingCommas: hashOf({ ...MACHINE, CDP_SEALED_STATE_KEYS: ',,' }, STATE_DIR),
                commaPassword: withSetting({ POSTHOG_DB_PASSWORD: ',' }),
                certificateCheckOff: withSetting({
                    KAFKA_WAREHOUSE_PRODUCER_ENABLE_SSL_CERTIFICATE_VERIFICATION: 'false',
                }),
                otherHost: withSetting({ CDP_REDIS_HOST: 'redis-b' }),
                otherBaseDir: hashOf({ ...MACHINE, BASE_DIR: '/srv/b' }, STATE_DIR),
            }).toEqual({
                elsewhere: here,
                settings: expect.not.stringMatching(here),
                inherited: expect.not.stringMatching(here),
                processEnv: expect.not.stringMatching(here),
                databaseEmptied: expect.not.stringMatching(database),
                certificate: withSetting({ KAFKA_CLIENT_CERT_KEY_B64: 'YW5vdGhlci1rZXk=' }),
                sealingOff: expect.not.stringMatching(here),
                sealingCommas: hashOf({ ...MACHINE, CDP_SEALED_STATE_KEYS: '' }, STATE_DIR),
                commaPassword: expect.not.stringMatching(withSetting({ POSTHOG_DB_PASSWORD: '' })),
                certificateCheckOff: expect.not.stringMatching(
                    withSetting({ KAFKA_WAREHOUSE_PRODUCER_ENABLE_SSL_CERTIFICATE_VERIFICATION: 'true' })
                ),
                otherHost: withSetting({ CDP_REDIS_HOST: 'redis-a' }),
                otherBaseDir: hashOf({ ...MACHINE, BASE_DIR: '/srv/a' }, STATE_DIR),
            })
            expect(here).toMatch(/^[0-9a-f]{64}$/)
        })

        it.each<[string, string, string, string]>([
            [
                'URL whose userinfo holds a slash',
                'DATABASE_URL',
                'postgres://posthog:o/ne@cluster-b:5432/posthog',
                'postgres://reader:t/wo@cluster-c:6432/other',
            ],
            [
                'URL whose userinfo holds a comma',
                'DATABASE_URL',
                'postgres://posthog:o,ne@cluster-b:5432/posthog',
                'postgres://reader:t,wo@cluster-c:6432/other',
            ],
            [
                'URL whose userinfo holds an at sign',
                'DATABASE_URL',
                'postgres://posthog:o@ne@cluster-b/posthog',
                'postgres://reader:t@wo@cluster-c/other',
            ],
            [
                'URL whose userinfo is percent-encoded',
                'DATABASE_URL',
                'postgres://posthog:o%2Fn%40e@cluster-b/posthog',
                'postgres://reader:t%2Cwo@cluster-c/other',
            ],
            [
                'value holding several URLs',
                'DATABASE_URL',
                'postgres://a:one@h1/db,postgres://b:two@h2/db',
                'redis://c:three@h3/0,redis://d:four@h4/1',
            ],
            [
                'URL with a password in its query',
                'DATABASE_URL',
                'postgres://cluster-a/posthog?password=one&sslrootcert=/srv/a/ca.pem',
                'postgres://cluster-b/other?password=two',
            ],
            ['bare password setting', 'POSTHOG_DB_PASSWORD', 'one', 'two'],
            [
                'keyword-form connection string',
                'DATABASE_URL',
                'host=cluster-a user=posthog password=one dbname=posthog',
                'host=cluster-b user=reader password=two dbname=other',
            ],
            [
                'keyword-form password under a setting not named as one',
                'CDP_WATCHER_HOG_COST_TIMING',
                'host=cluster-a password=one',
                'host=cluster-b PASSWORD = two',
            ],
            ['URL setting without a scheme', 'POSTHOG_HOST_URL', 'cluster-a:8000/one', 'cluster-b:9000/two'],
            ['broker list', 'KAFKA_HOSTS', 'kafka-a:9092,kafka-b:9092', 'kafka-c:9093'],
            [
                'broker list named as a list',
                'KAFKA_WARPSTREAM_INGESTION_PRODUCER_METADATA_BROKER_LIST',
                'kafka-a:9092',
                'kafka-b:9093',
            ],
            [
                'URL under a setting not named as one',
                'CDP_WATCHER_HOG_COST_TIMING',
                'https://user:one@host-a/x',
                'https://other:two@host-b/y',
            ],
            [
                'credentials without a scheme under a setting not named as one',
                'CDP_WATCHER_HOG_COST_TIMING',
                'user:one@host-a',
                'other:two@host-b',
            ],
            ['SASL user name', 'KAFKA_WAREHOUSE_PRODUCER_SASL_USERNAME', 'reader-a', 'reader-b'],
            ['bare address', 'PERSONHOG_LEADER_ADDR', 'router-a:50051', 'router-b:50052'],
            [
                'host and port under a setting not named as one',
                'CDP_WATCHER_HOG_COST_TIMING',
                'router-a:50051',
                'router-b:50052',
            ],
        ])('keeps every part of a %s out of the config hash', (_class, key, value, other) => {
            expect(withSetting({ [key]: value })).toEqual(withSetting({ [key]: other }))
        })
    })

    it.each<[string, string, number | null, number | null]>([
        [
            'a group with members',
            'GROUP        cdp-processed-events-consumer\nCOORDINATOR  0\nSTATE        Stable\nBALANCER     range\nMEMBERS      2\nTOTAL-LAG    3\n',
            2,
            3,
        ],
        [
            'an empty group',
            'GROUP        cdp-processed-events-consumer\nSTATE        Empty\nMEMBERS      0\nTOTAL-LAG    0\n',
            0,
            0,
        ],
        [
            'a group that never existed',
            'GROUP        cdp-processed-events-consumer\nCOORDINATOR  0\nSTATE        Dead\nBALANCER     \nMEMBERS      0\nTOTAL-LAG    0\n',
            0,
            0,
        ],
        ['output it cannot read', 'unable to dial: dial tcp 127.0.0.1:9092: connect: connection refused\n', null, null],
        [
            'a group whose coordinator answered an error',
            'GROUP        cdp-intake-transactional-email-consumer\nCOORDINATOR  0\nSTATE        \nBALANCER     \nMEMBERS      0\nTOTAL-LAG    0\nERROR        COORDINATOR_LOAD_IN_PROGRESS\n',
            0,
            null,
        ],
        [
            'a group with a partition whose offsets rpk could not read',
            'GROUP        cdp-intake-transactional-email-consumer\nCOORDINATOR  0\nSTATE        Stable\nBALANCER     range\nMEMBERS      1\nTOTAL-LAG    0\n\nTOPIC                           PARTITION  CURRENT-OFFSET  LOG-START-OFFSET  LOG-END-OFFSET  LAG  MEMBER-ID  CLIENT-ID  HOST  ERROR\ncdp_intake_transactional_email  0          -               -                 -               -    m-1        intake     host  NOT_LEADER_FOR_PARTITION\n',
            1,
            null,
        ],
    ])('reads the members and lag of %s from rpk', (_name, output, members, lag) => {
        expect(membersOf(output)).toBe(members)
        expect(lagOf(output)).toBe(lag)
    })

    it.each<[string, NodeJS.ProcessEnv, Record<string, string>, { group: string; topics: string[] }[]]>([
        [
            'the events consumer on its configured topic',
            {},
            {},
            [
                { group: 'cdp-processed-events-consumer', topics: ['clickhouse_events_json'] },
                { group: 'cdp-ses-webhooks-consumer', topics: ['cdp_ses_webhooks'] },
                { group: 'cdp-intake-transactional-email-consumer', topics: ['cdp_intake_transactional_email'] },
                { group: 'cdp-intake-workflow-webhook-consumer', topics: ['cdp_intake_workflow_webhook'] },
            ],
        ],
        [
            'the group the runner env overrides',
            { CDP_EVENTS_CONSUMER_GROUP_ID: 'scenario-events' },
            {},
            [
                { group: 'scenario-events', topics: ['clickhouse_events_json'] },
                { group: 'cdp-ses-webhooks-consumer', topics: ['cdp_ses_webhooks'] },
                { group: 'cdp-intake-transactional-email-consumer', topics: ['cdp_intake_transactional_email'] },
                { group: 'cdp-intake-workflow-webhook-consumer', topics: ['cdp_intake_workflow_webhook'] },
            ],
        ],
        [
            'the events topic under the Kafka prefix the roles inherit',
            { KAFKA_PREFIX: 'scenario_' },
            {},
            [
                { group: 'cdp-processed-events-consumer', topics: ['scenario_clickhouse_events_json'] },
                { group: 'cdp-ses-webhooks-consumer', topics: ['scenario_cdp_ses_webhooks'] },
                {
                    group: 'cdp-intake-transactional-email-consumer',
                    topics: ['scenario_cdp_intake_transactional_email'],
                },
                { group: 'cdp-intake-workflow-webhook-consumer', topics: ['scenario_cdp_intake_workflow_webhook'] },
            ],
        ],
        [
            'the group and topic a profile sets',
            {},
            { CDP_EVENTS_CONSUMER_GROUP_ID: 'scenario-events', CDP_EVENTS_CONSUMER_TOPIC: 'scenario_events_json' },
            [
                { group: 'scenario-events', topics: ['scenario_events_json'] },
                { group: 'cdp-ses-webhooks-consumer', topics: ['cdp_ses_webhooks'] },
                { group: 'cdp-intake-transactional-email-consumer', topics: ['cdp_intake_transactional_email'] },
                { group: 'cdp-intake-workflow-webhook-consumer', topics: ['cdp_intake_workflow_webhook'] },
            ],
        ],
    ])('moves %s', (_name, env, settings, groups) => {
        expect(consumerGroupsOf(roleSpecs(env, { url: 'http://edge' }, secretsOf({}), STATE_DIR, settings))).toEqual(
            groups
        )
    })

    it.each<[string, NodeJS.ProcessEnv, Record<string, string>, string[]]>([
        [
            'their configured names',
            {},
            {},
            ['cdp_intake_transactional_email', 'cdp_intake_workflow_webhook', 'cdp_intake_dlq'],
        ],
        [
            'the Kafka prefix the roles inherit',
            { KAFKA_PREFIX: 'scenario_' },
            {},
            [
                'scenario_cdp_intake_transactional_email',
                'scenario_cdp_intake_workflow_webhook',
                'scenario_cdp_intake_dlq',
            ],
        ],
        [
            'the dead-letter topic a profile sets',
            {},
            { CDP_INTAKE_DLQ_TOPIC: 'scenario_intake_dlq' },
            ['cdp_intake_transactional_email', 'cdp_intake_workflow_webhook', 'scenario_intake_dlq'],
        ],
    ])('creates the intake topics and their dead-letter topic under %s', (_name, env, settings, topics) => {
        expect(intakeTopicsOf(roleSpecs(env, { url: 'http://edge' }, secretsOf({}), STATE_DIR, settings))).toEqual(
            topics
        )
    })

    it.each<[string, string, string[]]>([
        [
            'topics it created and topics that were there',
            'TOPIC                   STATUS\ncdp_intake_dlq          OK\ncdp_intake_transactional_email  TOPIC_ALREADY_EXISTS: The topic has already been created\n',
            [],
        ],
        [
            'a topic the broker refused',
            'TOPIC           STATUS\ncdp_intake_dlq  POLICY_VIOLATION: Unsupported configuration\n',
            ['cdp_intake_dlq: POLICY_VIOLATION: Unsupported configuration'],
        ],
        [
            'a create rpk could not run',
            'unable to dial: dial tcp 127.0.0.1:9092: connect: connection refused\n',
            ['unable to dial: dial tcp 127.0.0.1:9092: connect: connection refused'],
        ],
    ])('reads the failures of a topic create from rpk: %s', (_name, output, failures) => {
        expect(topicCreateFailures(output)).toEqual(failures)
    })

    it.each<[string, string, string[]]>([
        [
            'a clean seek of a group that never committed',
            'TOPIC                   PARTITION  PRIOR-OFFSET  CURRENT-OFFSET\nclickhouse_events_json  0          -1            0\n',
            [],
        ],
        [
            'a partition the broker refused while the group has a member',
            'TOPIC                   PARTITION  PRIOR-OFFSET  CURRENT-OFFSET  ERROR\nclickhouse_events_json  0          -1            -1              INVALID_OPERATION: seeking a non-empty group is not allowed.\n',
            ['clickhouse_events_json/0: INVALID_OPERATION: seeking a non-empty group is not allowed.'],
        ],
        [
            'a topic that does not exist yet, so has nothing to skip',
            'unable to list all offsets successfully: UNKNOWN_TOPIC_OR_PARTITION: This server does not host this topic-partition.\n',
            [],
        ],
        [
            'a seek rpk could not run',
            'unable to fetch offsets for "scenario-probe-t4-nobroker": unable to dial: dial tcp 127.0.0.1:1: connect: connection refused\n',
            [
                'unable to fetch offsets for "scenario-probe-t4-nobroker": unable to dial: dial tcp 127.0.0.1:1: connect: connection refused',
            ],
        ],
    ])('reads the partition errors of %s from rpk', (_name, output, failures) => {
        expect(seekFailures(output)).toEqual(failures)
    })

    it('reports a Redis that accepts but never answers as down instead of hanging', async () => {
        const silent = net.createServer(() => {})
        await new Promise<void>((resolve) => silent.listen(0, '127.0.0.1', resolve))
        const { port } = silent.address() as net.AddressInfo
        try {
            await expect(pingRedis({ host: '127.0.0.1', port })).rejects.toThrow()
        } finally {
            silent.close()
        }
    }, 4_000)

    it('reports a running Kafka as up from the probe process under tsx', async () => {
        const probes = startProbeProcess({
            edgeUrl: undefined,
            postgresUrl: 'postgres://127.0.0.1:1/none',
            sesValkey: { host: '127.0.0.1', port: 1 },
            only: ['postgres', 'kafka'],
        })
        try {
            const down = (await probes.check()).map(({ name }) => name)

            expect(down).toEqual(['postgres'])
        } finally {
            probes.close()
        }
    }, 30_000)

    describe('run lock', () => {
        const children: ChildProcess[] = []

        afterEach(() => children.splice(0).forEach((child) => child.kill('SIGKILL')))

        const lockFromAnotherRunner = async (stateDir: string): Promise<{ child: ChildProcess; said: string }> => {
            const child = spawn(
                process.execPath,
                [
                    '--import',
                    'tsx',
                    '-e',
                    `require('./tests/scenarios/environment/processes').holdRunLock(${JSON.stringify(stateDir)}).then(
                         () => process.stdout.write('held'),
                         (error) => process.stdout.write(error.message)
                     )
                     setInterval(() => {}, 1000)`,
                ],
                { cwd: NODEJS_DIR, stdio: ['ignore', 'pipe', 'inherit'] }
            )
            children.push(child)
            const [said] = await once(child.stdout!, 'data')
            return { child, said: String(said) }
        }

        it('refuses a state dir a live runner holds, naming it, and takes it over once that runner dies', async () => {
            const stateDir = mkdtempSync(path.join(os.tmpdir(), 'scenario-state-'))
            const other = await lockFromAnotherRunner(stateDir)
            expect(other.said).toBe('held')

            await expect(holdRunLock(stateDir)).rejects.toThrow(
                `Scenario runner ${other.child.pid} is already running from ${stateDir}. Run \`kill ${other.child.pid}\`, then run the scenario again.`
            )

            other.child.kill('SIGKILL')
            await once(other.child, 'exit')
            await (
                await holdRunLock(stateDir)
            )()
        }, 20_000)

        it('lets exactly one of several runners that start together hold the state dir', async () => {
            const stateDir = mkdtempSync(path.join(os.tmpdir(), 'scenario-state-'))
            const runners = await Promise.all([1, 2, 3, 4].map(() => lockFromAnotherRunner(stateDir)))

            expect(runners.filter(({ said }) => said === 'held')).toHaveLength(1)
        }, 30_000)

        it('keeps holding the state dir when a peer hangs up before the answer', async () => {
            const stateDir = mkdtempSync(path.join(os.tmpdir(), 'scenario-state-'))
            const other = await lockFromAnotherRunner(stateDir)
            const address = lockAddress(stateDir)
            await Promise.all(
                Array.from({ length: 50 }, async () => {
                    const socket = net.connect(address)
                    socket.on('error', () => undefined)
                    await once(socket, 'connect')
                    socket.destroy()
                })
            )

            await expect(holdRunLock(stateDir)).rejects.toThrow(`Scenario runner ${other.child.pid} is already running`)
        }, 20_000)

        it('names the process that holds the state dir, not what it answers, when the answer is not a pid', async () => {
            const stateDir = mkdtempSync(path.join(os.tmpdir(), 'scenario-state-'))
            const impostor = net.createServer((socket) => socket.end('1; rm -rf ~'))
            await new Promise<void>((resolve) => impostor.listen(lockAddress(stateDir), resolve))
            try {
                const refusal = await holdRunLock(stateDir).catch((error: Error & { exitCode?: number }) => error)

                expect(refusal).toMatchObject({ exitCode: 2 })
                expect((refusal as Error).message).toBe(
                    `Process ${process.pid} holds ${stateDir} but does not answer with a pid; it may be a suspended scenario runner (resume it with fg). Run \`kill -CONT ${process.pid}; kill ${process.pid}\`, then run the scenario again.`
                )
            } finally {
                impostor.close()
            }
        }, 20_000)

        it('names a suspended runner that holds the state dir, and how to stop it', async () => {
            const stateDir = mkdtempSync(path.join(os.tmpdir(), 'scenario-state-'))
            const other = await lockFromAnotherRunner(stateDir)
            other.child.kill('SIGSTOP')

            await expect(holdRunLock(stateDir)).rejects.toMatchObject({
                exitCode: 2,
                message: expect.stringContaining(
                    `Process ${other.child.pid} holds ${stateDir} but does not answer with a pid; it may be a suspended scenario runner (resume it with fg). Run \`kill -CONT ${other.child.pid}; kill ${other.child.pid}\`, then run the scenario again.`
                ),
            })
        }, 20_000)

        it('frees the state dir for the next runner when released', async () => {
            const stateDir = mkdtempSync(path.join(os.tmpdir(), 'scenario-state-'))
            await (
                await holdRunLock(stateDir)
            )()

            expect((await lockFromAnotherRunner(stateDir)).said).toBe('held')
        }, 20_000)
        describe('roles another runner marked', () => {
            const rolesOf = (stateDir: string): ProcEntry[] => {
                const environ = ['PATH=/usr/bin', `SCENARIO_RUNNER=${stateDir}`]
                return [
                    proc(210, 210, 'sh node_modules/.bin/tsx src/index.ts', environ, OTHER_CHECKOUT),
                    proc(211, 210, 'node src/index.ts', environ, OTHER_CHECKOUT),
                ]
            }
            const listedRoles = '210 (sh node_modules/.bin/tsx src/index.ts), 211 (node src/index.ts)'

            it('names the runner and its roles in one kill while that runner holds its state dir', async () => {
                const stateDir = mkdtempSync(path.join(os.tmpdir(), 'scenario-state-'))
                const other = await lockFromAnotherRunner(stateDir)

                const error = await strangerConflict(rolesOf(stateDir))

                expect(error).toMatchObject({ exitCode: 2 })
                expect(error.message).toBe(
                    `Roles of scenario runner ${other.child.pid}, which uses ${stateDir}, are running: ${listedRoles}. That runner restarts roles that are killed, so run \`kill ${other.child.pid} 210 211\`, then run the scenario again.`
                )
            }, 20_000)

            it('resumes a suspended runner before killing it and its roles', async () => {
                const stateDir = mkdtempSync(path.join(os.tmpdir(), 'scenario-state-'))
                const other = await lockFromAnotherRunner(stateDir)
                other.child.kill('SIGSTOP')

                const error = await strangerConflict(rolesOf(stateDir))

                expect(error.message).toBe(
                    `Roles of scenario runner ${other.child.pid}, which uses ${stateDir} but does not answer with a pid and may be suspended, are running: ${listedRoles}. That runner restarts roles that are killed, so run \`kill -CONT ${other.child.pid}; kill ${other.child.pid} 210 211\`, then run the scenario again.`
                )
            }, 20_000)

            it('names the kill command for its roles once no runner holds its state dir', async () => {
                const stateDir = mkdtempSync(path.join(os.tmpdir(), 'scenario-state-'))

                const error = await strangerConflict([
                    ...rolesOf(stateDir),
                    proc(41, 41, 'bash ./bin/posthog-node', PLAIN_ENV, REPO),
                ])

                expect(error.message).toBe(
                    `CDP processes the scenario runner did not start are running: ${listedRoles}, 41 (bash ./bin/posthog-node). Use \`hogli down\` if hogli started them. Run \`kill 210 211 41\`, then run the scenario again.`
                )
            })
        })
    })

    describe('leftover scan on real processes', () => {
        const children: ChildProcess[] = []
        const holdsPipeThroughChild = `
            const child = require('child_process').spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)'], {
                stdio: ['ignore', 'inherit', 'ignore'],
            })
            child.on('spawn', () => process.stdout.write('ready'))
            setInterval(() => {}, 1000)
        `

        const launch = async (env: NodeJS.ProcessEnv): Promise<ChildProcess> => {
            const child = spawn(process.execPath, ['-e', holdsPipeThroughChild], {
                env,
                detached: true,
                stdio: ['ignore', 'pipe', 'ignore'],
            })
            children.push(child)
            await once(child.stdout!, 'data')
            return child
        }

        afterEach(() => {
            children.splice(0).forEach((child) => {
                try {
                    process.kill(-child.pid!, 'SIGKILL')
                } catch {}
            })
        })

        it('kills the whole group of a marked role and leaves an unmarked sibling running', async () => {
            const stateDir = path.join(os.tmpdir(), `scenario-leftovers-${process.pid}`)
            const [roleEnv] = roleSpecs(process.env, EDGE, secretsOf({}), stateDir)
            const { SCENARIO_RUNNER: _marker, ...plainEnv } = process.env
            const marked = await launch(roleEnv.env)
            const unmarked = await launch(plainEnv)

            const plan = planCleanup(readProcs(), process.pid, NODEJS_DIR, stateDir)
            expect(plan.groups).toContain(marked.pid)
            expect([...plan.groups, ...plan.pids]).not.toContain(unmarked.pid)

            const groupGone = once(marked.stdout!, 'close')
            await terminate({ groups: plan.groups.filter((pgid) => pgid === marked.pid), pids: [] }, 5000)
            await groupGone

            expect(unmarked.exitCode).toBeNull()
            expect(() => process.kill(-unmarked.pid!, 0)).not.toThrow()
        }, 10_000)

        it('resumes a frozen group so it stops on SIGTERM instead of waiting for SIGKILL', async () => {
            const frozen = await launch(process.env)
            process.kill(-frozen.pid!, 'SIGSTOP')
            while (processState(frozen.pid!) !== 'T') {
                await new Promise(setImmediate)
            }
            const exited = once(frozen, 'exit')

            await terminate({ groups: [frozen.pid!], pids: [] }, 5000)

            expect(await exited).toEqual([null, 'SIGTERM'])
        }, 15_000)

        it('returns only once a group that ignores SIGTERM has let go of its port', async () => {
            const stubborn = spawn(
                process.execPath,
                [
                    '-e',
                    "process.on('SIGTERM', () => {}); const server = require('http').createServer().listen(0, '127.0.0.1', () => process.stdout.write(String(server.address().port)))",
                ],
                { detached: true, stdio: ['ignore', 'pipe', 'ignore'] }
            )
            children.push(stubborn)
            const port = Number(String((await once(stubborn.stdout!, 'data'))[0]))

            await terminate({ groups: [stubborn.pid!], pids: [] }, 200)

            expect(await isPortFree(port)).toBe(true)
        }, 10_000)
    })

    describe('role supervisor on real processes', () => {
        const tempRoot = mkdtempSync(path.join(os.tmpdir(), 'scenario-supervisor-'))
        const tag = `stop-${process.pid}`
        const tagged = (): ProcEntry[] =>
            readProcs().filter((entry) => entry.environ?.includes(`SCENARIO_TEST_TAG=${tag}`))
        const supervisor = createSupervisor({
            command: process.execPath,
            args: ['-e', 'setInterval(() => {}, 1000)'],
            cwd: os.tmpdir(),
            logDir: mkdtempSync(path.join(tempRoot, 'logs-')),
            graceMs: 5000,
            restartBackoffMs: 0,
        })

        afterEach(() => supervisor.stop())

        afterAll(() => rmSync(tempRoot, { recursive: true, force: true }))

        it('stops a running role without recording its exit or starting it again', async () => {
            const [spec] = roleSpecs(process.env, EDGE, secretsOf({}), STATE_DIR)
            await supervisor.start([{ ...spec, env: { ...spec.env, SCENARIO_TEST_TAG: tag } }])
            expect(tagged()).toHaveLength(1)

            await supervisor.stop()
            await nextTimers(0)

            expect({ exits: supervisor.exits(), running: tagged() }).toEqual({ exits: [], running: [] })
        }, 15_000)

        it('records a role whose first start fails and retries it, instead of failing the start', async () => {
            const missing = createSupervisor({
                command: path.join(os.tmpdir(), `scenario-missing-${process.pid}`),
                args: [],
                cwd: os.tmpdir(),
                logDir: mkdtempSync(path.join(tempRoot, 'logs-')),
                graceMs: 1000,
                restartBackoffMs: 20,
            })
            const [spec] = roleSpecs(process.env, EDGE, secretsOf({}), STATE_DIR)
            try {
                await missing.start([spec])

                await waitForExpect(() => expect(missing.exits().length).toBeGreaterThanOrEqual(2), 5000, 20)
                const [first] = missing.exits()
                expect(first).toMatchObject({ role: spec.role, error: expect.stringContaining('ENOENT') })
                expect(first.relaunchedAt).toBeUndefined()
            } finally {
                await missing.stop()
            }
        }, 15_000)

        const blockEventLoopUntilZombie = (pid: number): void => {
            const deadline = Date.now() + 10_000
            while (processState(pid) !== 'Z') {
                if (Date.now() > deadline) {
                    throw new Error(`${pid} did not become a zombie within 10 s`)
                }
                Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 10)
            }
        }

        const READY = "process.on('SIGTERM', ON_SIGTERM); console.log('ready'); setInterval(() => {}, 1000)"

        const BUSY = 'Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 1000)'

        it.each([
            [
                'lets a role that stops on SIGTERM exit within its grace',
                '() => setTimeout(() => process.exit(0), 100)',
                { code: 0, signal: null },
                1000,
                false,
            ],
            [
                'kills a role that outlasts its grace and records when the SIGKILL went out',
                '() => {}',
                { killedAt: expect.any(String), code: null, signal: 'SIGKILL' },
                1000,
                false,
            ],
            [
                'lets a role launched as the environment launches it finish a SIGTERM that found its event loop busy',
                '() => setTimeout(() => process.exit(0), 100)',
                { code: 0, signal: null },
                5000,
                true,
            ],
        ])(
            'terminate %s, and records the exit as the valve',
            async (_story, onSigterm, exit, graceMs, launchedAsRole) => {
                const logDir = mkdtempSync(path.join(tempRoot, 'logs-'))
                const script = READY.replace('ON_SIGTERM', onSigterm)
                const terminating = createSupervisor({
                    ...(launchedAsRole
                        ? { command: ROLE_COMMAND.command, args: [...ROLE_COMMAND.args, '-e', `${script}; ${BUSY}`] }
                        : { command: process.execPath, args: ['-e', script] }),
                    cwd: os.tmpdir(),
                    logDir,
                    graceMs: 1000,
                    restartBackoffMs: 60_000,
                })
                const [spec] = roleSpecs(process.env, EDGE, secretsOf({}), STATE_DIR)
                try {
                    await terminating.start([spec])
                    await waitForExpect(
                        () => expect(readFileSync(path.join(logDir, `${nameOf(spec)}.log`), 'utf8')).toContain('ready'),
                        5000,
                        20
                    )

                    const termination = terminating.terminate(spec, graceMs)
                    await termination.release()

                    expect(termination.journal()).toEqual({
                        exit: { signalledAt: expect.any(String), exitedAt: expect.any(String), ...exit },
                    })
                    expect(terminating.exits()).toEqual([
                        expect.objectContaining({
                            role: spec.role,
                            code: exit.code,
                            signal: exit.signal,
                            byValve: true,
                        }),
                    ])
                } finally {
                    await terminating.stop()
                }
            },
            15_000
        )

        it.each([
            [
                'fails the release of a role still running after its SIGKILL, and keeps its exit unfinished',
                false,
                { signalledAt: expect.any(String), killedAt: expect.any(String) },
            ],
            [
                'fails the release of a role that exited after its deadline, though the release began later',
                true,
                {
                    signalledAt: expect.any(String),
                    killedAt: expect.any(String),
                    exitedAt: expect.any(String),
                    code: null,
                    signal: 'SIGKILL',
                },
            ],
        ])(
            '%s',
            async (_story, killLate, exit) => {
                const logDir = mkdtempSync(path.join(tempRoot, 'logs-'))
                const surviving = createSupervisor({
                    command: process.execPath,
                    args: ['-e', READY.replace('ON_SIGTERM', '() => {}')],
                    cwd: os.tmpdir(),
                    logDir,
                    graceMs: 1000,
                    restartBackoffMs: 60_000,
                    killedExitWithinMs: 200,
                })
                const [spec] = roleSpecs(process.env, EDGE, secretsOf({}), STATE_DIR)
                const realSignal = processes.signal
                const heldKill = jest.spyOn(processes, 'signal').mockImplementation((target, sig) => {
                    if (sig !== 'SIGKILL') {
                        return realSignal(target, sig)
                    }
                    if (killLate) {
                        setTimeout(() => realSignal(target, sig), 500)
                    }
                    return true
                })
                try {
                    await surviving.start([spec])
                    await waitForExpect(
                        () => expect(readFileSync(path.join(logDir, `${nameOf(spec)}.log`), 'utf8')).toContain('ready'),
                        5000,
                        20
                    )

                    const termination = surviving.terminate(spec, 100)
                    if (killLate) {
                        await waitForExpect(() => expect(surviving.exits()).toHaveLength(1), 5000, 20)
                    }

                    await expect(termination.release()).rejects.toThrow(
                        `${nameOf(spec)} did not exit 0.2s after its grace`
                    )
                    expect(termination.journal()).toEqual({ exit })
                } finally {
                    heldKill.mockRestore()
                    await surviving.stop()
                }
            },
            15_000
        )

        describe('with a liveness probe', () => {
            const LIVENESS = { period: '50ms', timeout: '50ms', failures: 3, initialDelay: '0s' }
            const healthRole = (answer: string): string =>
                `const log = process.env.SCENARIO_HEALTH_LOG; require('http').createServer((request, response) => { require('fs').appendFileSync(log, request.url + '\\n'); ${answer} }).listen(Number(process.env.HTTP_SERVER_PORT))`
            const probed = (logFile: string): number =>
                existsSync(logFile)
                    ? readFileSync(logFile, 'utf8')
                          .split('\n')
                          .filter((url) => url === '/_health').length
                    : 0

            const started = async (answer: string) => {
                const logDir = mkdtempSync(path.join(tempRoot, 'logs-'))
                const healthLog = path.join(logDir, 'health.log')
                const watched = createSupervisor({
                    command: process.execPath,
                    args: ['-e', healthRole(answer)],
                    cwd: os.tmpdir(),
                    logDir,
                    graceMs: 1000,
                    restartBackoffMs: 60_000,
                })
                const [spec] = roleSpecs(process.env, EDGE, secretsOf({}), STATE_DIR)
                await watched.start([{ ...spec, env: { ...spec.env, SCENARIO_HEALTH_LOG: healthLog } }], LIVENESS)
                return { watched, spec, probes: () => probed(healthLog) }
            }

            it.each([
                ['answers 503', 'response.statusCode = 503; response.end()'],
                ['never answers, as a stalled loop does', 'undefined'],
            ])(
                'kills a role that %s, and records the kill as its liveness probe',
                async (_, answer) => {
                    const { watched, spec } = await started(answer)
                    try {
                        await waitForExpect(
                            () =>
                                expect(watched.exits()).toEqual([
                                    expect.objectContaining({ role: spec.role, byValve: false, byLiveness: true }),
                                ]),
                            5000,
                            20
                        )
                    } finally {
                        await watched.stop()
                    }
                },
                15_000
            )

            it('leaves a role that answers alive running', async () => {
                const { watched, probes } = await started('response.end()')
                try {
                    await waitForExpect(() => expect(probes()).toBeGreaterThanOrEqual(2 * LIVENESS.failures), 5000, 20)

                    expect(watched.exits()).toEqual([])
                } finally {
                    await watched.stop()
                }
            }, 15_000)
        })

        it('refuses to kill a role that something else killed before its exit was reported', async () => {
            const killedElsewhere = createSupervisor({
                command: process.execPath,
                args: ['-e', 'setInterval(() => {}, 1000)'],
                cwd: os.tmpdir(),
                logDir: mkdtempSync(path.join(tempRoot, 'logs-')),
                graceMs: 1000,
                restartBackoffMs: 60_000,
            })
            const killedTag = `killed-${process.pid}`
            const [spec] = roleSpecs(process.env, EDGE, secretsOf({}), STATE_DIR)
            try {
                await killedElsewhere.start([{ ...spec, env: { ...spec.env, SCENARIO_TEST_TAG: killedTag } }])
                const [{ pid }] = readProcs().filter((entry) =>
                    entry.environ?.includes(`SCENARIO_TEST_TAG=${killedTag}`)
                )
                process.kill(pid, 'SIGKILL')
                blockEventLoopUntilZombie(pid)

                await expect(killedElsewhere.kill(spec, 2000)).rejects.toThrow(`${spec.role} is not running`)
                await waitForExpect(
                    () =>
                        expect(killedElsewhere.exits()).toEqual([
                            expect.objectContaining({ role: spec.role, signal: 'SIGKILL', byValve: false }),
                        ]),
                    5000,
                    20
                )
            } finally {
                await killedElsewhere.stop()
            }
        }, 15_000)
    })

    describe('up and reset', () => {
        const cacheHome = process.env.XDG_CACHE_HOME
        const realSpawn = childProcess.spawn
        const realExecFile = childProcess.execFile as (...args: unknown[]) => ChildProcess
        const stubRolePids = new Set<number>()
        const STARTED_WHILE_HELD = 'started while the dead member was still in the events group'
        const stubRole =
            "require('http').createServer((_request, response) => response.end(String(process.pid))).listen(Number(process.env.HTTP_SERVER_PORT))"
        const stubRoleExitingAfterHealth =
            "let answered = false; require('http').createServer((_request, response) => (answered ? process.exit(1) : response.end(() => (answered = true)))).listen(Number(process.env.HTTP_SERVER_PORT))"
        const deadLetterCheck = (topicsFile: string): string => `
            const created = require('fs').existsSync(${JSON.stringify(topicsFile)}) ? JSON.parse(require('fs').readFileSync(${JSON.stringify(topicsFile)}, 'utf8')) : []
            const deadLetter = process.env.CDP_INTAKE_DLQ_TOPIC || 'cdp_intake_dlq'
            if (process.env.CDP_DLQ_ENABLED === 'true' && !created.includes(deadLetter)) {
                console.error('the dead-letter topic ' + deadLetter + ' is not reachable')
                process.exit(1)
            }
        `
        const stubRoleNeverAnswering =
            "require('http').createServer(() => undefined).listen(Number(process.env.HTTP_SERVER_PORT))"
        const stubRoleBindingAfterHolder = `
            const port = Number(process.env.HTTP_SERVER_PORT)
            const bind = () =>
                require('net')
                    .connect(port, '127.0.0.1')
                    .once('connect', function () {
                        this.destroy()
                        require('http').createServer().listen(port)
                    })
                    .once('error', () => setTimeout(bind, 20))
            bind()
        `
        const templateSchema = scratchSchema(defaultConfig.DATABASE_URL, `scenario_up_${process.pid}`, [
            'posthog_hogfunctiontemplate',
        ])
        const templatesUrl = templateSchema.url
        const insertTemplates = `INSERT INTO posthog_hogfunctiontemplate (id, template_id, sha, name, code, code_language, inputs_schema, type, status, category, free, created_at, updated_at) SELECT gen_random_uuid(), template_id, 'scenario', template_id, '', 'hog', '[]', 'destination', 'stable', '[]', true, now(), now() FROM unnest($1::text[]) AS template_id`
        const templatesInDjango = async (): Promise<string[]> =>
            await withPostgres(
                async (client) =>
                    (
                        await client.query<{ template_id: string }>(
                            'SELECT template_id FROM posthog_hogfunctiontemplate ORDER BY template_id'
                        )
                    ).rows.map((row) => row.template_id),
                templatesUrl
            )
        const fakeHogli = `
            const fs = require('fs')
            const path = require('path')
            const args = process.argv.slice(2)
            const command = args.join(' ')
            const { values: flags, positionals } = require('util').parseArgs({
                args,
                allowPositionals: true,
                options: {
                    with: { type: 'string', multiple: true, default: [] },
                    without: { type: 'string', multiple: true, default: [] },
                    custom: { type: 'string' },
                    timeout: { type: 'string' },
                    d: { type: 'boolean' },
                },
            })
            const stateFile = path.join(__dirname, 'stack.json')
            const stack = JSON.parse(fs.readFileSync(stateFile, 'utf8'))
            const fail = (why) => {
                process.stderr.write(why + '\\n')
                process.exit(1)
            }
            const verb = positionals.join(' ')
            if (/ngrok/.test(command)) {
                fail('The command line names the tunnel process: ' + command)
            }
            if (verb === 'wait') {
                const answersAfterS = stack.busy ? 10 : 0
                if (!stack.running || Number(flags.timeout ?? 300) < answersAfterS) {
                    process.exit(3)
                }
                if (stack.hangs && !stack.ready) {
                    fs.writeFileSync(path.join(__dirname, 'hogli-group'), String(process.pid))
                    const ignoreTerm = stack.ignoresTerm ? "process.on('SIGTERM', () => undefined); " : ''
                    if (stack.ignoresTerm) {
                        process.on('SIGTERM', () => undefined)
                        setInterval(() => undefined, 60_000)
                    }
                    require('child_process').spawn(
                        process.execPath,
                        [
                            '-e',
                            ignoreTerm +
                                "require('fs').writeFileSync(process.argv[1], String(process.pid)); setInterval(() => undefined, 60_000)",
                            path.join(__dirname, 'waiting'),
                        ],
                        { stdio: 'ignore' }
                    )
                    return
                }
                if (stack.firstStartS !== undefined && Number(flags.timeout ?? 300) < stack.firstStartS) {
                    process.stderr.write('timeout: still not ready: capture (pending)\\n')
                    process.exit(2)
                }
                fs.writeFileSync(
                    stateFile,
                    JSON.stringify({
                        running: true,
                        ready: true,
                        services: stack.services,
                        restarted: stack.restarted,
                        inspectFails: stack.inspectFails,
                    })
                )
            } else if (verb === 'dev:generate') {
                const saved = fs.existsSync(process.env.HOGLI_MPROCS_PATH)
                    ? JSON.parse(fs.readFileSync(process.env.HOGLI_MPROCS_PATH, 'utf8'))._posthog
                    : { intents: ['product_analytics'], exclude_units: [] }
                const excluded = [...saved.exclude_units, ...flags.without]
                const units = ['backend', 'frontend', 'nodejs', 'ingestion-analytics-processor', 'ingestion-analytics-main-consumer', 'ngrok', ...saved.intents, ...flags.with].filter(
                    (unit) => !excluded.includes(unit)
                )
                const compose = 'docker compose -p posthog -f docker-compose.dev.yml -f docker-compose.profiles.yml'
                const composeShell =
                    'if [ "\${POSTHOG_SANDBOX:-}" = "1" ]; then echo "Sandbox" && echo "docker-compose ready" && sleep infinity; else ' +
                    compose + ' up --pull always -d || { echo "docker compose up failed"; exit 1; } && echo "docker-compose ready" && ' +
                    compose + ' logs --tail=100 -f; fi'
                fs.writeFileSync(
                    process.env.HOGLI_MPROCS_PATH,
                    'procs:\\n  docker-compose:\\n    shell: ' + JSON.stringify(composeShell) + '\\n' +
                        units.map((unit) => '  ' + unit + ':\\n    shell: bin/start-' + unit + '\\n').join('')
                )
            } else if (verb === 'up' && flags.d && flags.custom) {
                if (stack.running) {
                    fail('phrocs: detached phrocs already running')
                }
                if (!fs.existsSync(flags.custom)) {
                    fail('No mprocs config at ' + flags.custom)
                }
                const started = /^  (nodejs|frontend|ingestion-[a-z-]+|ngrok):/m.exec(fs.readFileSync(flags.custom, 'utf8'))
                if (started) {
                    fail('The config at ' + flags.custom + ' starts ' + started[1])
                }
                const ups = [...fs.readFileSync(flags.custom, 'utf8').matchAll(/ up (-.*?) -d /g)].map((up) => up[1])
                if (ups.join() !== '--pull always --no-recreate') {
                    fail('The config at ' + flags.custom + ' runs docker compose up ' + (ups.join(', then ') || 'nowhere') + ', which recreates the running containers')
                }
                fs.writeFileSync(
                    stateFile,
                    JSON.stringify({
                        running: true,
                        ready: false,
                        firstStartS: stack.firstStartS,
                        hangs: stack.hangs,
                        ignoresTerm: stack.ignoresTerm,
                        services: stack.services,
                        restarted: stack.restartsDuringStart,
                        inspectFails: stack.inspectFailsAfterStart,
                    })
                )
            } else if (verb === 'dev:sync-hog-templates') {
                const { Client } = require(${JSON.stringify(require.resolve('pg'))})
                const client = new Client({ connectionString: ${JSON.stringify(templatesUrl)} })
                client
                    .connect()
                    .then(() => client.query(${JSON.stringify(insertTemplates)}, [${JSON.stringify(STACK.templates)}]))
                    .then(() => client.end())
                    .then(
                        () => process.exit(0),
                        (error) => fail(String(error))
                    )
            } else {
                fail('The fake hogli has no command ' + command)
            }
        `
        const fakeDocker = `
            const fs = require('fs')
            const path = require('path')
            const args = process.argv.slice(2)
            const stack = JSON.parse(fs.readFileSync(path.join(__dirname, 'stack.json'), 'utf8'))
            const containers = (stack.services || ['kafka running', 'db running']).map((line, i) => {
                const [service, listed, policy = 'on-failure', code = '0', afterStart = listed] = line.split(' ')
                const id = 'c' + i
                const restarted = (stack.restarted || []).includes(service)
                return { id, service, state: restarted ? afterStart : listed, policy, code, restarted }
            })
            if (args[0] === 'ps') {
                const lists = ['--all', '--filter', 'label=com.docker.compose.project=posthog', '--filter', 'label=com.docker.compose.oneoff=False', '--format', '{{.ID}} {{.Label "com.docker.compose.service"}} {{.State}}']
                if (args.slice(1).join(' ') !== lists.join(' ')) {
                    process.stderr.write('unknown flag: ' + args.join(' ') + '\\n')
                    process.exit(125)
                }
                process.stdout.write(containers.map((c) => [c.id, c.service, c.state].join(' ') + '\\n').join(''))
                process.exit(0)
            }
            if (args.slice(0, 3).join(' ') === 'inspect --format {{.Id}} {{.HostConfig.RestartPolicy.Name}} {{.State.Status}} {{.State.ExitCode}}') {
                const asked = containers.filter((c) => args.slice(3).includes(c.id))
                process.stdout.write(asked.map((c) => [c.id + '0000', c.policy, c.state, c.code].join(' ') + '\\n').join(''))
                process.exit(0)
            }
            if (args.slice(0, 3).join(' ') === 'inspect --format {{.Id}} {{index .Config.Labels "com.docker.compose.service"}} {{.HostConfig.RestartPolicy.Name}} {{.State.Status}} {{.State.ExitCode}} {{.State.StartedAt}}') {
                if (stack.inspectFails) {
                    process.stderr.write(stack.inspectFails + '\\n')
                    process.exit(1)
                }
                const row = (c) => [c.id + '0000', c.service, c.policy, c.state, c.code, c.restarted ? 'restarted' : 'first']
                const asked = args.slice(3).map((id) => [id, containers.find((c) => id === c.id || id === c.id + '0000')])
                process.stdout.write(asked.filter(([, c]) => c).map(([, c]) => row(c).join(' ') + '\\n').join(''))
                process.stderr.write(asked.filter(([, c]) => !c).map(([id]) => 'Error: No such object: ' + id + '\\n').join(''))
                process.exit(asked.every(([, c]) => c) ? 0 : 1)
            }
            if (args.join(' ') === 'volume ls --format {{.Name}}') {
                process.stdout.write((stack.volumes || []).join('\\n') + '\\n')
                process.exit(0)
            }
            const [exec, container, rpk, noun, verb, group] = args
            const [, , , , , , to, position, topicsFlag, topic, allowNew] = args
            if ([exec, container, rpk, noun, verb, args[5]].join(' ') === 'exec posthog-kafka-1 rpk topic create --') {
                const created = path.join(__dirname, 'topics.json')
                const topics = fs.existsSync(created) ? JSON.parse(fs.readFileSync(created, 'utf8')) : []
                const asked = args.slice(6)
                const present = asked.filter((topic) => topics.includes(topic))
                fs.writeFileSync(created, JSON.stringify([...new Set([...topics, ...asked])]))
                process.stdout.write(
                    'TOPIC  STATUS\\n' +
                        asked
                            .map((topic) => topic + '  ' + (present.includes(topic) ? 'TOPIC_ALREADY_EXISTS: The topic has already been created' : 'OK') + '\\n')
                            .join('')
                )
                process.exit(present.length > 0 ? 1 : 0)
            }
            const describes = args.length === 6 && verb === 'describe'
            const seeks =
                args.length === 11 &&
                verb === 'seek' &&
                to === '--to' &&
                ['start', 'end'].includes(position) &&
                topicsFlag === '--topics' &&
                allowNew === '--allow-new-topics'
            if ([exec, container, rpk, noun].join(' ') !== 'exec posthog-kafka-1 rpk group' || !(describes || seeks)) {
                process.stderr.write('The fake docker has no command ' + args.join(' ') + '\\n')
                process.exit(1)
            }
            const held = path.join(__dirname, 'dead-member-held')
            const leaving = path.join(__dirname, 'dead-member-leaving')
            if (describes && fs.existsSync(leaving)) {
                fs.rmSync(held, { force: true })
                fs.rmSync(leaving)
            }
            const members = fs.existsSync(held) ? 1 : 0
            if (seeks) {
                const answer = path.join(__dirname, 'seek')
                if (fs.existsSync(answer)) {
                    const { stdout, stderr, code } = JSON.parse(fs.readFileSync(answer, 'utf8'))
                    process.stdout.write(stdout)
                    process.stderr.write(stderr)
                    process.exit(code)
                }
                if (members > 0) {
                    process.stdout.write(
                        'TOPIC  PARTITION  PRIOR-OFFSET  CURRENT-OFFSET  ERROR\\n' +
                            topic + '  0          -1            -1              INVALID_OPERATION: seeking a non-empty group is not allowed.\\n'
                    )
                    process.exit(1)
                }
                const offsets = path.join(__dirname, 'offsets.json')
                const groups = fs.existsSync(offsets) ? JSON.parse(fs.readFileSync(offsets, 'utf8')) : {}
                groups[group] = { ...groups[group], [topic]: position }
                fs.writeFileSync(offsets, JSON.stringify(groups))
                process.stdout.write('TOPIC  PARTITION  PRIOR-OFFSET  CURRENT-OFFSET\\n' + topic + '  0  -1  0\\n')
                process.exit(0)
            }
            if (members > 0) {
                fs.writeFileSync(path.join(__dirname, 'held-member-seen'), '')
            }
            process.stdout.write(
                'GROUP        ' + group + '\\nCOORDINATOR  0\\nSTATE        ' + (members > 0 ? 'Stable' : 'Empty') +
                    '\\nBALANCER     range\\nMEMBERS      ' + members + '\\nTOTAL-LAG    0\\n'
            )
        `
        const jobsSchema = scratchSchema(defaultConfig.CYCLOTRON_NODE_DATABASE_URL!, `scenario_reset_${process.pid}`, [
            'cyclotron_jobs',
        ])
        const cyclotronUrl = jobsSchema.url
        const cyclotronFromEnv = process.env.CYCLOTRON_NODE_DATABASE_URL
        const testRedis = { host: '127.0.0.1', port: 6379 }
        const jobsLeft = async (): Promise<string[]> =>
            await withPostgres(
                async (client) =>
                    (
                        await client.query<{ status: string }>(
                            'SELECT status::text AS status FROM cyclotron_jobs ORDER BY status'
                        )
                    ).rows.map((row) => row.status),
                cyclotronUrl
            )
        const everyGroupAtEnd = (): Record<string, Record<string, string>> =>
            Object.fromEntries(
                consumerGroupsOf(roleSpecs(process.env, { url: 'http://edge' }, secretsOf({}), STATE_DIR)).map(
                    ({ group, topics }) => [group, Object.fromEntries(topics.map((topic) => [topic, 'end']))]
                )
            )
        const topicsCreated = (): string[] =>
            existsSync(path.join(fakes, 'topics.json'))
                ? (parseJSON(readFileSync(path.join(fakes, 'topics.json'), 'utf8')) as string[]).sort()
                : []
        const offsetsOf = (): Record<string, Record<string, string>> =>
            existsSync(path.join(fakes, 'offsets.json'))
                ? parseJSON(readFileSync(path.join(fakes, 'offsets.json'), 'utf8'))
                : {}
        let fakes = ''
        let cacheDir = ''
        let stranger: ChildProcess | undefined
        let leftover: ChildProcess | undefined
        let environment: Environment | undefined
        let portHolder: http.Server | undefined
        let unspawnable: Role | undefined
        let losesItsPort: Role | undefined
        let takesPortOnExit: Role | undefined
        let exitsAfterHealth: Role | undefined
        let exitGoesUnreported: Role | undefined
        let neverAnswers: Role | undefined
        let reachedKafka: Error | undefined

        const logOf = (role: Role): string => path.join(process.env.XDG_CACHE_HOME!, 'posthog-scenarios', `${role}.log`)
        const healthOf = async (role: Role): Promise<number> =>
            (await internalFetch(`http://127.0.0.1:${ROLE_PORTS[role]}/_health`)).status
        const holdPort = async (port: number, answersAfter: Promise<unknown> = Promise.resolve()): Promise<void> => {
            portHolder = http.createServer((_request, response) => void answersAfter.then(() => response.end()))
            await new Promise<void>((resolve) => portHolder!.listen(port, '127.0.0.1', resolve))
        }
        const bindWithoutListening = async (port: number): Promise<() => void> => {
            const holder = spawn(
                'python3',
                [
                    '-c',
                    "import socket,sys,time; s=socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(('127.0.0.1', int(sys.argv[1]))); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0); print('bound', flush=True); time.sleep(60)",
                    String(port),
                ],
                { stdio: ['ignore', 'pipe', 'inherit'] }
            )
            const said = await new Promise<string>((resolve, reject) => {
                holder.once('error', reject)
                holder.once('exit', (code) => reject(new Error(`python3 exited with ${code} before it bound the port`)))
                holder.stdout!.once('data', (chunk) => resolve(String(chunk).trim()))
            })
            if (said !== 'bound') {
                holder.kill('SIGKILL')
                throw new Error(`python3 said ${said} instead of bound`)
            }
            return () => holder.kill('SIGKILL')
        }
        const holdDeadMember = (): void => {
            rmSync(path.join(fakes, 'held-member-seen'), { force: true })
            writeFileSync(path.join(fakes, 'dead-member-held'), '')
        }
        const releaseDeadMember = (): void => writeFileSync(path.join(fakes, 'dead-member-leaving'), '')
        const untilMemberSeen = (settled: Promise<string>): Promise<string> =>
            Promise.race([
                waitForExpect(
                    () => expect(existsSync(path.join(fakes, 'held-member-seen'))).toBe(true),
                    20_000,
                    50
                ).then(() => 'member seen'),
                settled.then((outcome) => `settled before the release: ${outcome}`),
            ])
        const startedWhileMemberHeld = (): Role[] =>
            (Object.keys(ROLE_PORTS) as Role[]).filter(
                (role) => existsSync(logOf(role)) && readFileSync(logOf(role), 'utf8').includes(STARTED_WHILE_HELD)
            )
        const teardownOf = async (edgeUrl: string): Promise<{ edge: number | string; lock: string }> => ({
            edge: await internalFetch(`${edgeUrl}/_health`).then(
                (answer) => answer.status,
                () => 'unreachable'
            ),
            lock: await holdRunLock(path.join(process.env.XDG_CACHE_HOME!, 'posthog-scenarios')).then(
                async (release) => {
                    await release()
                    return 'free'
                },
                (error: Error) => error.message
            ),
        })
        const writeStack = (stack: {
            running: boolean
            ready: boolean
            busy?: boolean
            firstStartS?: number
            hangs?: boolean
            ignoresTerm?: boolean
            services?: string[]
            volumes?: string[]
            restartsDuringStart?: string[]
            inspectFailsAfterStart?: string
        }): void => writeFileSync(path.join(fakes, 'stack.json'), JSON.stringify(stack))
        const stackOf = (): { running: boolean; ready: boolean } =>
            parseJSON(readFileSync(path.join(fakes, 'stack.json'), 'utf8'))
        const environmentOf = (roleHealthyWithinMs?: number): Environment =>
            createEnvironment({
                hogli: { command: path.join(fakes, 'hogli'), cwd: fakes },
                docker: path.join(fakes, 'docker'),
                postgresUrl: templatesUrl,
                sesRateLimiterValkey: testRedis,
                roleHealthyWithinMs,
            })

        beforeAll(async () => {
            await templateSchema.create()
            await jobsSchema.create()
        })

        afterAll(async () => {
            await templateSchema.drop()
            await jobsSchema.drop()
        })

        beforeEach(async () => {
            fakes = mkdtempSync(path.join(os.tmpdir(), 'scenario-fakes-'))
            writeFake(path.join(fakes, 'hogli'), fakeHogli)
            writeFake(path.join(fakes, 'docker'), fakeDocker)
            writeStack({ running: true, ready: true })
            process.env.CYCLOTRON_NODE_DATABASE_URL = cyclotronUrl
            await withPostgres((client) => client.query('DELETE FROM cyclotron_jobs'), cyclotronUrl)
            await withPostgres(async (client) => {
                await client.query('DELETE FROM posthog_hogfunctiontemplate')
                await client.query(insertTemplates, [STACK.templates])
            }, templatesUrl)
            const realTerminate = processes.terminate
            jest.spyOn(processes, 'terminate').mockImplementation((plan, graceMs) => {
                const foreign = [...plan.groups, ...plan.pids].filter((pid) => !stubRolePids.has(pid))
                return foreign.length > 0
                    ? Promise.reject(new Error(`The up test would kill ${foreign.join(', ')}.`))
                    : realTerminate(plan, graceMs)
            })
            jest.spyOn(childProcess, 'spawn').mockImplementation(((
                command: string,
                args: string[],
                options: SpawnOptions
            ) => {
                if (command.endsWith(path.join('bin', 'hogli')) && command !== path.join(fakes, 'hogli')) {
                    throw new Error('The up test reached the dev stack.')
                }
                const launchesRole =
                    command === ROLE_COMMAND.command && ROLE_COMMAND.args.every((arg, i) => args[i] === arg)
                if (!launchesRole) {
                    return realSpawn(command, args, options)
                }
                if (options.env?.PLUGIN_SERVER_MODE === unspawnable) {
                    return realSpawn(path.join(NODEJS_DIR, 'no-such-tsx'), args, options)
                }
                const mode = options.env?.PLUGIN_SERVER_MODE
                const script =
                    mode === losesItsPort
                        ? stubRoleBindingAfterHolder
                        : mode === exitsAfterHealth
                          ? stubRoleExitingAfterHealth
                          : mode === neverAnswers
                            ? stubRoleNeverAnswering
                            : stubRole
                const groupAtStart = `if (require('fs').existsSync(${JSON.stringify(path.join(fakes, 'dead-member-held'))})) console.log(${JSON.stringify(STARTED_WHILE_HELD)})\n`
                const role = realSpawn(
                    process.execPath,
                    ['-e', groupAtStart + deadLetterCheck(path.join(fakes, 'topics.json')) + script],
                    options
                )
                if (mode === losesItsPort) {
                    void holdPort(ROLE_PORTS[losesItsPort!], once(role, 'exit'))
                    losesItsPort = undefined
                }
                if (mode === exitsAfterHealth) {
                    exitsAfterHealth = undefined
                }
                role.once('exit', () => {
                    if (takesPortOnExit !== undefined && mode === takesPortOnExit) {
                        void holdPort(ROLE_PORTS[takesPortOnExit])
                        takesPortOnExit = undefined
                    }
                })
                stubRolePids.add(role.pid!)
                if (mode === exitGoesUnreported) {
                    const unreported = Object.assign(new EventEmitter(), {
                        pid: role.pid,
                        exitCode: null,
                        signalCode: null,
                    })
                    role.once('spawn', () => unreported.emit('spawn'))
                    return unreported
                }
                return role
            }) as unknown as typeof childProcess.spawn)
            const guardedExecFile = jest.spyOn(childProcess, 'execFile').mockImplementation(((
                file: string,
                ...rest: unknown[]
            ) => {
                if (file !== path.join(fakes, 'docker')) {
                    reachedKafka ??= new Error(
                        `The up test ran ${file} ${(rest[0] as string[]).join(' ')} instead of the fake docker.`
                    )
                    throw reachedKafka
                }
                return realExecFile(file, ...rest)
            }) as unknown as typeof childProcess.execFile) as unknown as (...args: unknown[]) => ChildProcess
            Object.defineProperty(guardedExecFile, promisify.custom, {
                value: (...args: unknown[]) =>
                    new Promise((resolve, reject) => {
                        guardedExecFile(...args, (error: Error | null, stdout: string, stderr: string) =>
                            error ? reject(Object.assign(error, { stdout, stderr })) : resolve({ stdout, stderr })
                        )
                    }),
            })
            cacheDir = mkdtempSync(path.join(os.tmpdir(), 'scenario-cache-'))
            process.env.XDG_CACHE_HOME = cacheDir
        })

        afterEach(async () => {
            await environment?.down()
            environment = undefined
            if (existsSync(path.join(fakes, 'hogli-group'))) {
                processes.signal(-Number(readFileSync(path.join(fakes, 'hogli-group'), 'utf8')), 'SIGKILL')
            }
            portHolder?.close()
            portHolder = undefined
            unspawnable = undefined
            losesItsPort = undefined
            takesPortOnExit = undefined
            exitsAfterHealth = undefined
            exitGoesUnreported = undefined
            if (cyclotronFromEnv === undefined) {
                delete process.env.CYCLOTRON_NODE_DATABASE_URL
            } else {
                process.env.CYCLOTRON_NODE_DATABASE_URL = cyclotronFromEnv
            }
            neverAnswers = undefined
            jest.restoreAllMocks()
            stranger?.kill('SIGKILL')
            leftover?.kill('SIGKILL')
            leftover = undefined
            if (cacheHome === undefined) {
                delete process.env.XDG_CACHE_HOME
            } else {
                process.env.XDG_CACHE_HOME = cacheHome
            }
            rmSync(fakes, { recursive: true, force: true })
            rmSync(cacheDir, { recursive: true, force: true })
            const reached = reachedKafka
            reachedKafka = undefined
            if (reached) {
                throw reached
            }
        })

        it('waits for a dead consumer to leave the events group before it starts the roles', async () => {
            holdDeadMember()
            environment = environmentOf()

            const up = environment.up(NEVER_ABORTED).then(
                () => 'up',
                (error: unknown) => String(error)
            )
            const seen = await untilMemberSeen(up)
            releaseDeadMember()

            expect({
                seen,
                up: await up,
                startedWhileMemberHeld: startedWhileMemberHeld(),
            }).toEqual({
                seen: 'member seen',
                up: 'up',
                startedWhileMemberHeld: [],
            })
        }, 45_000)

        it.each<[string, { running: boolean; ready: boolean; busy?: boolean; firstStartS?: number }, string[]]>([
            ['a running stack', { running: true, ready: true }, STACK.templates],
            [
                'a running stack whose phrocs answers slowly, without starting it again',
                { running: true, ready: true, busy: true },
                STACK.templates,
            ],
            [
                'a stack that is still starting, without starting it again',
                { running: true, ready: false },
                STACK.templates,
            ],
            ['a stack hogli cannot reach', { running: false, ready: false }, STACK.templates],
            [
                'a stack hogli cannot reach, whose first start builds for longer than the default wait',
                { running: false, ready: false, firstStartS: 1800 },
                STACK.templates,
            ],
            ['a stack whose Django lacks the templates', { running: true, ready: true }, []],
        ])(
            'brings up %s through hogli and ends with the templates in Django',
            async (_name, stack, templates) => {
                writeStack(stack)
                await withPostgres(
                    (client) =>
                        client.query('DELETE FROM posthog_hogfunctiontemplate WHERE NOT (template_id = ANY($1))', [
                            templates,
                        ]),
                    templatesUrl
                )
                environment = environmentOf()

                await environment.up(NEVER_ABORTED)

                expect({ stack: stackOf(), templates: await templatesInDjango() }).toEqual({
                    stack: { running: true, ready: true },
                    templates: [...STACK.templates].sort(),
                })
            },
            30_000
        )

        it('names the existing dev services it keeps when it starts the stack', async () => {
            writeStack({
                running: false,
                ready: false,
                services: [
                    'kafka running',
                    'kafka-init exited no 0',
                    'db running',
                    'clickhouse running',
                    'opensearch-init running no 0 exited',
                ],
                volumes: ['posthog_clickhouse-data'],
                restartsDuringStart: ['opensearch-init'],
            })
            const said = jest.spyOn(process.stderr, 'write')
            environment = environmentOf()

            try {
                await environment.up(NEVER_ABORTED)

                expect(said).toHaveBeenCalledWith(
                    expect.stringContaining(
                        'Keeping the existing dev services as they are: clickhouse, db, kafka, opensearch-init.'
                    )
                )
            } finally {
                said.mockRestore()
            }
        }, 30_000)

        it.each([
            [
                'a container that is not running, which would start with its old mounts',
                ['db running', 'kafka-init exited no 0', 'clickhouse exited on-failure 0'],
                ['posthog_clickhouse-data'],
                'The dev services clickhouse have containers that are not running',
            ],
            [
                'a ClickHouse container whose data is not on its named volume yet',
                ['db running', 'clickhouse running'],
                ['posthog_postgres-15-data'],
                'The dev services clickhouse still keep their data on anonymous volumes',
            ],
        ])(
            'refuses to keep %s, before hogli starts anything',
            async (_case, services, volumes, refusal) => {
                writeStack({ running: false, ready: false, services, volumes })
                environment = environmentOf()

                await expect(environment.up(NEVER_ABORTED)).rejects.toMatchObject({
                    name: 'StackNotReadyError',
                    message: expect.stringContaining(refusal),
                })
                expect(stackOf()).toMatchObject({ running: false, ready: false })
            },
            30_000
        )

        it.each([
            [
                'started again',
                {},
                'The dev services kafka, temporal-ui started again while the runner started the stack',
            ],
            [
                'cannot be read again',
                {
                    inspectFailsAfterStart:
                        'Cannot connect to the Docker daemon at unix:///tmp/No such container/docker.sock. Is the docker daemon running?',
                },
                'Cannot connect to the Docker daemon',
            ],
        ])(
            'refuses a stack whose kept containers %s after hogli started it',
            async (_case, stack, message) => {
                writeStack({
                    running: false,
                    ready: false,
                    services: ['kafka running', 'db running', 'temporal-ui running no 0'],
                    restartsDuringStart: ['kafka', 'temporal-ui'],
                    ...stack,
                })
                environment = environmentOf()

                await expect(environment.up(NEVER_ABORTED)).rejects.toMatchObject({
                    message: expect.stringContaining(message),
                })
            },
            30_000
        )

        it.each([
            ['stop on SIGTERM', false],
            ['ignore SIGTERM', true],
        ])(
            'stops the first start of the stack when the run is cancelled while hogli waits for it, when hogli and its waiter %s',
            async (_, ignoresTerm) => {
                writeStack({ running: false, ready: false, hangs: true, ignoresTerm })
                environment = environmentOf()
                const cancel = new AbortController()

                const up = environment.up(cancel.signal).then(
                    () => 'up',
                    (error: Error) => error.name
                )
                await waitForExpect(() => expect(existsSync(path.join(fakes, 'waiting'))).toBe(true), 10_000, 20)
                const waiting = Number(readFileSync(path.join(fakes, 'waiting'), 'utf8'))
                cancel.abort()

                expect(await up).toBe('AbortError')
                await waitForExpect(() => expect(() => process.kill(waiting, 0)).toThrow(), 5000, 20)
            },
            30_000
        )

        it('records a role that dies and starts it again', async () => {
            const role = 'cdp-processed-events'
            environment = environmentOf()
            await environment.up(NEVER_ABORTED)
            const health = `http://127.0.0.1:${ROLE_PORTS[role]}/_health`
            const killed = Number(await (await internalFetch(health)).text())

            process.kill(killed, 'SIGKILL')

            await waitForExpect(async () => {
                const answer = await internalFetch(health)
                expect(answer.status).toBe(200)
                expect(Number(await answer.text())).not.toBe(killed)
            }, 15_000)
            expect(environment.exits()).toEqual([
                expect.objectContaining({ role, signal: 'SIGKILL', byValve: false, relaunchedAt: expect.any(String) }),
            ])
        }, 30_000)

        it('kills a role on a valve, sees the old process gone, records the exit as the valve and starts it again', async () => {
            const role = 'cdp-cyclotron-worker-email'
            environment = environmentOf()
            await environment.up(NEVER_ABORTED)
            const health = `http://127.0.0.1:${ROLE_PORTS[role]}/_health`
            const killed = Number(await (await internalFetch(health)).text())

            const actuation = await environment.actuate({ kind: 'kill', role })

            expect(await actuation.observed()).toBe(true)
            expect(() => process.kill(killed, 0)).toThrow()
            await waitForExpect(async () => {
                const answer = await internalFetch(health)
                expect(Number(await answer.text())).not.toBe(killed)
            }, 15_000)
            await actuation.release()
            expect(environment.exits()).toEqual([expect.objectContaining({ role, signal: 'SIGKILL', byValve: true })])
        }, 30_000)

        it('starts every replica a profile asks for, lists each one, and kills only replica 0 on a valve', async () => {
            const role = 'cdp-cyclotron-worker-email'
            environment = environmentOf()
            await environment.up(NEVER_ABORTED)
            await environment.reset({}, { [role]: 2 })
            const pidAt = async (url: string): Promise<number> =>
                Number(await (await internalFetch(`${url}/_health`)).text())
            const [first, second] = environment.roles().filter(({ name }) => name === role)
            const before = { first: await pidAt(first.url), second: await pidAt(second.url) }

            const actuation = await environment.actuate({ kind: 'kill', role })

            expect(await actuation.observed()).toBe(true)
            await waitForExpect(async () => expect(await pidAt(first.url)).not.toBe(before.first), 15_000)
            expect({
                handles: environment.roles().map(({ name, replica, url }) => ({ name, replica, url })),
                replica0: environment.role(role).url,
                secondUntouched: await pidAt(second.url),
                exits: environment.exits().map(({ role, replica, byValve }) => ({ role, replica, byValve })),
                secondLogged: existsSync(path.join(process.env.XDG_CACHE_HOME!, 'posthog-scenarios', `${role}-1.log`)),
            }).toEqual({
                handles: CdpRole.options.flatMap((name) => [
                    { name, replica: 0, url: `http://127.0.0.1:${ROLE_PORTS[name]}` },
                    ...(name === role ? [{ name, replica: 1, url: `http://127.0.0.1:${ROLE_PORTS[name] + 100}` }] : []),
                ]),
                replica0: `http://127.0.0.1:${ROLE_PORTS[role]}`,
                secondUntouched: before.second,
                exits: [{ role, replica: 0, byValve: true }],
                secondLogged: true,
            })
        }, 30_000)

        it("keeps dropping the roles' Postgres connections in every database on their servers until release, and spares every other one", async () => {
            environment = environmentOf()
            await environment.up(NEVER_ABORTED)
            const connect = async (
                url: string,
                applicationName: string
            ): Promise<{ client: Client; ended: Promise<void>; backend: number }> => {
                const client = new Client({ connectionString: url, application_name: applicationName })
                const ended = new Promise<void>((resolve) => client.on('error', () => resolve()))
                await client.connect()
                const backend = (await client.query<{ pid: number }>('SELECT pg_backend_pid() AS pid')).rows[0].pid
                return { client, ended, backend }
            }
            const tag = `${process.pid}-${Date.now()}`
            const pool = await connect(templatesUrl, 'cdp-cyclotron-worker-hogflow')
            const jobs = await connect(cyclotronUrl, `scenario-${tag}`)
            const bystanders = [
                await connect(templatesUrl, `bystander-${tag}`),
                await connect(cyclotronUrl, `bystander-${tag}`),
            ]
            const sessions = [pool, jobs, ...bystanders]
            try {
                const actuation = await environment.actuate({ kind: 'pg.terminate', share: 1 })

                expect(await actuation.observed()).toBe(true)
                await Promise.all([pool.ended, jobs.ended])
                const alive = await withPostgres(
                    async (client) =>
                        (
                            await client.query<{ pid: number }>(
                                'SELECT pid FROM pg_stat_activity WHERE pid = ANY($1::int[]) ORDER BY pid',
                                [sessions.map(({ backend }) => backend)]
                            )
                        ).rows.map(({ pid }) => pid),
                    templatesUrl
                )
                expect(alive).toEqual(bystanders.map(({ backend }) => backend).sort((x, y) => x - y))
                const reconnected = await connect(cyclotronUrl, 'cdp-cyclotron-worker-hogflow')
                sessions.push(reconnected)
                let reconnectedDropped = false
                void reconnected.ended.then(() => (reconnectedDropped = true))
                await waitForExpect(() => expect(reconnectedDropped).toBe(true), 5_000)
                await actuation.release()
                const afterRelease = await connect(cyclotronUrl, 'cdp-cyclotron-worker-hogflow')
                sessions.push(afterRelease)
                await expect(
                    Promise.race([afterRelease.ended.then(() => 'dropped'), nextTimers(1_000).then(() => 'kept')])
                ).resolves.toBe('kept')
            } finally {
                await Promise.all(sessions.map(({ client }) => client.end().catch(() => undefined)))
            }
        }, 30_000)

        it('fails a drop that cannot reach the read replica, after dropping the role sessions on the main server', async () => {
            const readonlyFromEnv = process.env.DATABASE_READONLY_URL
            process.env.DATABASE_READONLY_URL = 'postgres://posthog:posthog@127.0.0.1:1/posthog'
            try {
                environment = environmentOf()
                await environment.up(NEVER_ABORTED)
                const client = new Client({
                    connectionString: templatesUrl,
                    application_name: `scenario-${process.pid}-${Date.now()}`,
                })
                const ended = new Promise<void>((resolve) => client.on('error', () => resolve()))
                await client.connect()
                try {
                    await expect(environment.actuate({ kind: 'pg.terminate', share: 1 })).rejects.toThrow(
                        'ECONNREFUSED 127.0.0.1:1'
                    )
                    await ended
                } finally {
                    await client.end().catch(() => undefined)
                }
            } finally {
                if (readonlyFromEnv === undefined) {
                    delete process.env.DATABASE_READONLY_URL
                } else {
                    process.env.DATABASE_READONLY_URL = readonlyFromEnv
                }
            }
        }, 30_000)

        it("drops the dose's share of the sessions it targets, rounded up, and no other session", async () => {
            environment = environmentOf()
            await environment.up(NEVER_ABORTED)
            const tag = `${process.pid}-${Date.now()}`
            const open = (name: string) =>
                Promise.all(
                    [1, 2, 3].map(async (n) => {
                        const client = new Client({
                            connectionString: templatesUrl,
                            application_name: `scenario-${tag}-${name}-${n}`,
                        })
                        let ended = false
                        client.on('error', () => (ended = true))
                        await client.connect()
                        return { client, ended: () => ended }
                    })
                )
            const [targeted, bystanders] = [await open('targeted'), await open('bystander')]
            const answering = (sessions: typeof targeted) =>
                Promise.all(
                    sessions
                        .filter(({ ended }) => !ended())
                        .map(async ({ client }) => (await client.query<{ one: number }>('SELECT 1 AS one')).rows[0].one)
                )
            try {
                const terminated = await terminateRoleConnections(templatesUrl, 0.5, {
                    names: [],
                    prefix: `scenario-${tag}-targeted-`,
                })

                await waitForExpect(() => expect(targeted.filter(({ ended }) => ended())).toHaveLength(2))
                expect({
                    terminated,
                    targeted: await answering(targeted),
                    bystanders: await answering(bystanders),
                }).toEqual({ terminated: 2, targeted: [1], bystanders: [1, 1, 1] })
            } finally {
                await Promise.all([...targeted, ...bystanders].map(({ client }) => client.end().catch(() => undefined)))
            }
        })

        it('freezes a role on a valve, sees it stopped, and resumes the same process on release', async () => {
            const role = 'cdp-cyclotron-worker-hogflow'
            environment = environmentOf()
            await environment.up(NEVER_ABORTED)
            const health = `http://127.0.0.1:${ROLE_PORTS[role]}/_health`
            const frozen = Number(await (await internalFetch(health)).text())

            const actuation = await environment.actuate({ kind: 'freeze', role })

            expect(await actuation.observed()).toBe(true)
            expect(processState(frozen)).toBe('T')
            await actuation.release()
            expect(Number(await (await internalFetch(health)).text())).toBe(frozen)
            expect(environment.exits()).toEqual([])
        }, 30_000)

        it('brings every role up healthy, and keeps a role that stops answering out of the dependency health', async () => {
            const hung: Role = 'cdp-cyclotron-worker-hogflow'
            environment = environmentOf()

            await environment.up(NEVER_ABORTED)

            const health = await Promise.all(CdpRole.options.map(async (role) => [role, await healthOf(role)]))
            const edge = (await internalFetch(`${environment.edgeUrl()}/_health`)).status
            const pid = Number(await (await internalFetch(`http://127.0.0.1:${ROLE_PORTS[hung]}/_health`)).text())
            process.kill(pid, 'SIGSTOP')
            const { down } = await environment.dependencyHealth().finally(() => process.kill(pid, 'SIGCONT'))
            expect({
                health: Object.fromEntries(health),
                edge,
                rolesDown: down.filter(({ name }) => name in ROLE_PORTS),
            }).toEqual({
                health: Object.fromEntries(CdpRole.options.map((role) => [role, 200])),
                edge: 200,
                rolesDown: [],
            })
        }, 30_000)

        it.each<[string, Role, () => void]>([
            [
                'loses its port to another server that answers /_health',
                'cdp-processed-events',
                () => {
                    losesItsPort = 'cdp-processed-events'
                },
            ],
            [
                'answers /_health once, then exits',
                'cdp-api',
                () => {
                    exitsAfterHealth = 'cdp-api'
                },
            ],
            [
                'cannot be spawned',
                'cdp-cyclotron-worker-email',
                () => {
                    unspawnable = 'cdp-cyclotron-worker-email'
                },
            ],
            [
                'stays alive without answering /_health',
                'cdp-cyclotron-worker-hogflow',
                () => {
                    neverAnswers = 'cdp-cyclotron-worker-hogflow'
                },
            ],
        ])(
            'fails naming a role that %s and its log, stopping every role and freeing the state dir',
            async (_name, role, arrange) => {
                arrange()
                const earlierRoles = new Set(stubRolePids)
                environment = environmentOf(5000)

                const failure = await environment.up(NEVER_ABORTED).then(
                    () => null,
                    (error: Error) => error.message
                )

                expect(failure).toMatch(new RegExp(`^${role} `))
                expect(failure).toContain(logOf(role))
                const alive = [...stubRolePids].filter((pid) => {
                    if (earlierRoles.has(pid)) {
                        return false
                    }
                    try {
                        return process.kill(pid, 0)
                    } catch {
                        return false
                    }
                })
                expect(alive).toEqual([])
                const release = await holdRunLock(realpathSync(path.join(cacheDir, 'posthog-scenarios')))
                await release()
            },
            30_000
        )

        const answerOn = async (port: number): Promise<() => void> => {
            await holdPort(port)
            return () => undefined
        }
        it.each<[string, string, number, (port: number) => Promise<() => void>]>([
            ['answers on', 'cdp-processed-events', ROLE_PORTS['cdp-processed-events'], answerOn],
            [
                'binds without listening on',
                'cdp-processed-events',
                ROLE_PORTS['cdp-processed-events'],
                bindWithoutListening,
            ],
            ['answers on', 'provider edge', 4566, answerOn],
            ['binds without listening on', 'provider edge', 4566, bindWithoutListening],
        ])(
            'refuses a port another process %s, held for %s, naming the port and how to see its holder',
            async (_how, owner, port, hold) => {
                const release = await hold(port)
                try {
                    environment = environmentOf()

                    await expect(environment.up(NEVER_ABORTED)).rejects.toMatchObject({
                        exitCode: 2,
                        message: expect.stringContaining(
                            `${port} (${owner}). Find the processes that hold them with \`ss -ltnp 'sport = :${port}'\`, stop them, then run the scenario again.`
                        ),
                    })
                } finally {
                    release()
                }
            },
            30_000
        )

        it.each<[string, () => Promise<void>]>([
            ['', async () => {}],
            [
                ' after a role crashed during the card',
                async () => {
                    process.kill([...stubRolePids].at(-1)!, 'SIGKILL')
                    await waitForExpect(() => expect(environment!.exits()).toHaveLength(1), 5_000)
                },
            ],
        ])(
            'brings every role back healthy on reset%s',
            async (_name, arrange) => {
                environment = environmentOf()
                await environment.up(NEVER_ABORTED)
                await arrange()

                await environment.reset({})

                const health = await Promise.all(CdpRole.options.map(async (role) => [role, await healthOf(role)]))
                expect(Object.fromEntries(health)).toEqual(
                    Object.fromEntries(CdpRole.options.map((role) => [role, 200]))
                )
            },
            30_000
        )

        it("starts every consumer group past the records an interrupted run left, before the first card's reset", async () => {
            environment = environmentOf()

            await environment.up(NEVER_ABORTED)

            expect(offsetsOf()).toEqual(everyGroupAtEnd())
        })

        it('creates the intake topics a profile names when the card starts', async () => {
            environment = environmentOf()
            await environment.up(NEVER_ABORTED)

            await environment.reset({ CDP_INTAKE_DLQ_TOPIC: 'scenario_intake_dlq' })

            expect(topicsCreated()).toEqual([
                'cdp_intake_dlq',
                'cdp_intake_transactional_email',
                'cdp_intake_workflow_webhook',
                'scenario_intake_dlq',
            ])
        })

        it('accepts sends on the configuration sets the profile names, once the card starts', async () => {
            environment = environmentOf()
            await environment.up(NEVER_ABORTED)

            await environment.reset({
                SES_TRACKED_CONFIGURATION_SET: 'profile-tracking',
                SES_UNTRACKED_CONFIGURATION_SET: 'profile-untracked',
            })

            expect([
                await sendThrough(environment.edgeUrl(), 'profile-tracking'),
                await sendThrough(environment.edgeUrl(), 'profile-untracked'),
            ]).toEqual(['sent', 'sent'])
        })

        it("starts the next card without the last card's unfinished jobs, spent SES tokens or events backlog, keeping the resident backlog", async () => {
            const { limiter, close } = sesLimiterOn(testRedis)
            const claim = { key: SES_RATE_LIMIT_KEY, requested: 5, capacity: 5, refillPerSecond: 0.001 }
            environment = environmentOf()
            await environment.up(NEVER_ABORTED)
            await withPostgres(
                (client) =>
                    client.query(
                        "INSERT INTO cyclotron_jobs (id, team_id, queue_name, status, priority, scheduled, created, last_transition) SELECT gen_random_uuid(), team, 'hog', status::public.cyclotronjobstatus, 0, now(), now(), now() FROM unnest($1::int[], $2::text[]) AS job(team, status)",
                        [
                            [9999001, 9999001, 9999001, RESIDENT_TEAMS_FROM],
                            ['available', 'running', 'completed', 'running'],
                        ]
                    ),
                cyclotronUrl
            )
            try {
                await limiter.claimUpTo(claim)
                const fault = await internalFetch(`${environment.edgeUrl()}/_faults`, {
                    method: 'POST',
                    headers: { 'content-type': 'application/json' },
                    body: JSON.stringify({ name: 'ses.reject', params: { type: 'rejected' }, dose: { share: 1 } }),
                })
                const sendBefore = await sendThrough(environment.edgeUrl())

                await environment.reset({})

                expect({
                    jobs: await jobsLeft(),
                    tokens: await limiter.claimUpTo(claim),
                    offsets: offsetsOf(),
                    sends: [fault.status, sendBefore, await sendThrough(environment.edgeUrl())],
                }).toEqual({
                    jobs: ['completed', 'running'],
                    tokens: 5,
                    offsets: everyGroupAtEnd(),
                    sends: [201, 'MessageRejected', 'sent'],
                })
            } finally {
                await forgetSesBucket(testRedis)
                await close()
            }
        }, 30_000)

        it('waits for a stopped role to leave the events group before it moves the group to the end', async () => {
            environment = environmentOf()
            await environment.up(NEVER_ABORTED)
            holdDeadMember()

            const reset = environment.reset({}).then(
                () => 'reset',
                (error: unknown) => String(error)
            )
            const seen = await untilMemberSeen(reset)
            releaseDeadMember()

            expect({
                seen,
                reset: await reset,
                offsets: offsetsOf(),
                startedWhileMemberHeld: startedWhileMemberHeld(),
            }).toEqual({
                seen: 'member seen',
                reset: 'reset',
                offsets: everyGroupAtEnd(),
                startedWhileMemberHeld: [],
            })
        }, 45_000)

        it.each<[string, { stdout: string; stderr: string; code: number }, string | null]>([
            [
                'a topic that does not exist yet',
                {
                    stdout: '',
                    stderr: 'unable to list all offsets successfully: UNKNOWN_TOPIC_OR_PARTITION: This server does not host this topic-partition.\n',
                    code: 1,
                },
                null,
            ],
            [
                'a partition the broker refused to move',
                {
                    stdout:
                        'TOPIC                 PARTITION  PRIOR-OFFSET  CURRENT-OFFSET  ERROR\n' +
                        'scenario_seek_events  0          -1            -1              INVALID_OPERATION: seeking a non-empty group is not allowed.\n',
                    stderr: '',
                    code: 1,
                },
                'Could not move scenario-seek-group to the end of scenario_seek_events:\nscenario_seek_events/0: INVALID_OPERATION: seeking a non-empty group is not allowed.',
            ],
        ])(
            'moves the events group past %s only when rpk reports no failed partition',
            async (_name, rpkSeek, failure) => {
                environment = environmentOf()
                await environment.up(NEVER_ABORTED)
                writeFileSync(path.join(fakes, 'seek'), JSON.stringify(rpkSeek))

                const outcome = await environment
                    .reset({
                        CDP_EVENTS_CONSUMER_GROUP_ID: 'scenario-seek-group',
                        CDP_EVENTS_CONSUMER_TOPIC: 'scenario_seek_events',
                    })
                    .then(
                        () => null,
                        (error: Error) => error.message
                    )

                expect(outcome).toEqual(failure)
            },
            30_000
        )

        it.each<[string, Role, string, () => void]>([
            [
                'loses its port to another server that answers /_health',
                'cdp-processed-events',
                'code 1',
                () => {
                    losesItsPort = 'cdp-processed-events'
                },
            ],
            [
                'cannot be spawned',
                'cdp-cyclotron-worker-email',
                'ENOENT',
                () => {
                    unspawnable = 'cdp-cyclotron-worker-email'
                },
            ],
        ])(
            'fails a reset at once naming a role that %s, why, and its log, and tears the environment down',
            async (_name, role, why, arrange) => {
                environment = environmentOf()
                await environment.up(NEVER_ABORTED)
                const edgeUrl = environment.edgeUrl()
                arrange()

                const failure = await environment.reset({}).then(
                    () => null,
                    (error: Error) => error.message
                )

                expect(failure).toMatch(new RegExp(`^${role} `))
                expect(failure).toContain(why)
                expect(failure).toContain(logOf(role))
                const others = CdpRole.options.filter((other) => other !== role)
                expect({
                    ...(await teardownOf(edgeUrl)),
                    rolePortsHeld: (
                        await Promise.all(
                            others.map(async (other) => ((await isPortFree(ROLE_PORTS[other])) ? [] : [other]))
                        )
                    ).flat(),
                }).toEqual({ edge: 'unreachable', lock: 'free', rolePortsHeld: [] })
            },
            30_000
        )

        it('names a role whose exit never arrives after SIGKILL and still frees the edge and the state dir on down', async () => {
            exitGoesUnreported = 'cdp-processed-events'
            environment = environmentOf()
            await environment.up(NEVER_ABORTED)
            const edgeUrl = environment.edgeUrl()

            const failure = await environment.down().then(
                () => null,
                (error: Error) => error.message
            )

            expect({ failure, ...(await teardownOf(edgeUrl)) }).toEqual({
                failure: expect.stringMatching(/^cdp-processed-events \(pid \d+\) did not exit after SIGKILL/),
                edge: 'unreachable',
                lock: 'free',
            })
        }, 20_000)

        it('refuses a reset when another server takes a role port while the roles are stopped', async () => {
            environment = environmentOf()
            await environment.up(NEVER_ABORTED)
            takesPortOnExit = 'cdp-processed-events'

            await expect(environment.reset({})).rejects.toMatchObject({
                exitCode: 2,
                message: expect.stringContaining(
                    "6760 (cdp-processed-events). Find the processes that hold them with `ss -ltnp 'sport = :6760'`"
                ),
            })
        }, 30_000)

        it('cleans up its own leftover role when its cache home is reached through a symlink', async () => {
            const stateDir = path.join(cacheDir, 'posthog-scenarios')
            mkdirSync(stateDir)
            const role = spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)'], {
                env: { ...process.env, SCENARIO_RUNNER: stateDir },
                detached: true,
                stdio: 'ignore',
            })
            leftover = role
            await once(role, 'spawn')
            stubRolePids.add(role.pid!)
            const linked = path.join(fakes, 'cache-link')
            symlinkSync(cacheDir, linked)
            process.env.XDG_CACHE_HOME = linked
            environment = environmentOf()

            await environment.up(NEVER_ABORTED)

            await waitForExpect(() => expect(role.signalCode).toBe('SIGTERM'), 5_000)
        }, 30_000)

        it('refuses a stranger again when retried after a refused up, instead of reporting itself as the holder', async () => {
            const {
                SCENARIO_RUNNER: _marker,
                PLUGIN_SERVER_MODE: _mode,
                NODEJS_CAPABILITY_GROUPS: _groups,
                ...plainEnv
            } = process.env
            const hold = path.join(fakes, 'hold.cjs')
            writeFileSync(hold, 'Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0)')
            stranger = spawn(process.execPath, ['--require', hold, 'src/index.ts'], {
                cwd: NODEJS_DIR,
                env: plainEnv,
                stdio: 'ignore',
            })
            await once(stranger, 'spawn')
            const environment = createEnvironment()
            const refusal = {
                exitCode: 2,
                message: expect.stringMatching(
                    new RegExp(`Run \`kill (\\d+ )*${stranger.pid}( \\d+)*\`, then run the scenario again\\.$`)
                ),
            }

            await expect(environment.up(NEVER_ABORTED)).rejects.toMatchObject(refusal)
            await expect(environment.up(NEVER_ABORTED)).rejects.toMatchObject(refusal)
        }, 20_000)
    })
})
