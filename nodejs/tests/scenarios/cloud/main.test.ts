import { createHash } from 'crypto'
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'fs'
import os from 'os'
import path from 'path'
import { parse, stringify } from 'yaml'

import { parseJSON } from '~/common/utils/json-parse'

import { FAILOVER_RELEASE_WITHIN_MS } from '../environment/failover'
import { FakeProjectApi, startFakeProjectApi } from '../scorecard/fake-project-api'
import { storeTokenPathOf } from '../store/client'
import { TestStore, UNREACHABLE_STORE, startTestStore, storeEnvOf } from '../store/test-store'
import { FakeCloud, FakeCloudOptions, ReaderMinute } from './fake-cloud'
import { PROFILE } from './fixtures'
import { STOP_TIMEOUT_S, STOP_WAIT_MS } from './host'
import { lease } from './lease'
import { Controller, main } from './main'
import { loadRunInputs } from './profile'
import { POLL_MS } from './stack'

const T = new Date('2026-03-02T10:00:00.000Z')
const HOUR_MS = 60 * 60 * 1000
const COMMIT = 'c0ffee0000000000000000000000000000000000'
const OWNER = 'arn:aws:sts::000000000000:assumed-role/scenario-run-controller/person'
const OTHER_ACCOUNT = '111111111111'
const FAILOVER_CARD = 'cyclotron-failover-under-load'
const GIVEN_RUN_ID = '0a1b2c3d-4e5f-8a6b-8c7d-9e0f1a2b3c4d'
const RUNNER_PROFILE = readFileSync(path.join(__dirname, '..', 'profiles', 'synthetic.yaml'), 'utf8')

type Setup = {
    profile?: (profile: typeof PROFILE) => unknown
    cloud?: Partial<FakeCloudOptions>
    onMaster?: boolean
    arrange?: (cloud: FakeCloud) => void
    env?: NodeJS.ProcessEnv
    uncommitted?: string
    cards?: Record<string, string>
}

const PAIRED_CARD = 'paired-destination-errors'

const pairedCard = (driveFor = '60s'): string => {
    const card = parse(readFileSync(path.join(__dirname, '..', 'cards', 'destination-errors.yaml'), 'utf8'))
    return stringify({
        ...card,
        id: PAIRED_CARD,
        pair: true,
        unpaired: undefined,
        drive: { ...card.drive, for: driveFor },
        invariants: [...card.invariants, { name: 'no_loss' }],
    })
}

const sha256 = (text: string): string => createHash('sha256').update(text).digest('hex')

const minutes = (from: number, to: number, max: number, avg: number): ReaderMinute[] =>
    Array.from({ length: to - from + 1 }, (_, i) => ({ minute: from + i, max, avg }))

const IDLE_THEN_PROMOTED = [
    ...minutes(-5, -3, 1, 1),
    ...minutes(-2, -2, 2, 1.6),
    ...minutes(-1, -1, 1.5, 1.2),
    ...minutes(0, 0, 4, 2.4),
    ...minutes(1, 2, 8, 6),
]

describe('cloud controller', () => {
    let dir: string
    let now: Date
    let cloud: FakeCloud
    let out: string[]
    let err: string[]
    let interrupt: (() => void) | undefined
    let onSleep: (() => Promise<void> | void) | undefined
    let api: FakeProjectApi

    const profilePath = (): string => path.join(dir, 'profile.yaml')

    function prepare({
        profile = (p) => p,
        cloud: options = {},
        onMaster = true,
        arrange = () => undefined,
        env = api.credentials,
        uncommitted,
        cards = {},
    }: Setup = {}): {
        controller: Controller
    } {
        writeFileSync(profilePath(), stringify(profile(structuredClone(PROFILE))))
        writeFileSync(path.join(dir, 'runner.yaml'), RUNNER_PROFILE)
        cloud = new FakeCloud({ now: () => now, ...options })
        arrange(cloud)
        const controller: Controller = {
            aws: cloud,
            origin: {
                head: () => COMMIT,
                onMaster: (commit) => Promise.resolve(onMaster && commit === COMMIT),
                cardAt: (commit, id) => {
                    if (commit === COMMIT && id in cards) {
                        return cards[id]
                    }
                    if (commit !== COMMIT || id === uncommitted) {
                        throw new Error(
                            `fatal: path 'nodejs/tests/scenarios/cards/${id}.yaml' does not exist in '${commit}'`
                        )
                    }
                    return readFileSync(path.join(__dirname, '..', 'cards', `${id}.yaml`), 'utf8')
                },
            },
            now: () => now,
            sleep: async (ms) => {
                now = new Date(now.getTime() + ms)
                await onSleep?.()
            },
            onInterrupt: (handler) => {
                interrupt = handler
                return () => {
                    interrupt = undefined
                }
            },
            env: { HOME: dir, ...env },
            print: (line) => out.push(line),
            warn: (line) => err.push(line),
        }
        return { controller }
    }

    async function leaseAt(at: Date, controller: Controller): Promise<string> {
        now = at
        const manifest = await lease(
            controller,
            { ...loadRunInputs(profilePath()), card: { id: FAILOVER_CARD, failsOver: true } },
            {
                owner: OWNER,
                commit: COMMIT,
            }
        )
        return manifest.runId
    }

    const leasedRunId = (): string =>
        /^Leased run (\S+) until/.exec(out.find((line) => line.startsWith('Leased run'))!)![1]

    const lastReceipt = (runId: string): unknown => {
        const key = [...cloud.objects.keys()]
            .filter((name) => name.startsWith(`runs/${runId}/receipts/`))
            .sort()
            .at(-1)
        return parseJSON(cloud.objects.get(key!)!)
    }

    const released = (runId: string): number => out.filter((line) => line === `Released run ${runId}.`).length

    const schedulesFor = (runId: string): string[] =>
        [...cloud.schedules.values()]
            .filter(({ target }) => target.Input.includes(runId))
            .map(({ expression }) => expression)
            .sort()

    const published = (): Record<string, unknown> => {
        expect(api.captured).toHaveLength(1)
        return api.captured[0].properties
    }

    const cardOf = (runId: string): { startedAt: number; endedAt: number } => {
        const key = [...cloud.objects.keys()].find(
            (key) => key.startsWith(`runs/${runId}/evidence/run/`) && key.endsWith('/scorecard.json')
        )!
        const { event } = parseJSON(cloud.objects.get(key)!) as { event: { started_at: string; ended_at: string } }
        return { startedAt: Date.parse(event.started_at), endedAt: Date.parse(event.ended_at) }
    }

    beforeAll(async () => {
        api = await startFakeProjectApi()
    })

    afterAll(() => api.close())

    beforeEach(() => {
        api.captured.length = 0
        dir = mkdtempSync(path.join(os.tmpdir(), 'scenario-cloud-'))
        now = T
        out = []
        err = []
        interrupt = undefined
        onSleep = undefined
    })

    afterEach(() => rmSync(dir, { recursive: true, force: true }))

    it.each<[string, string, Record<string, number>, string, RegExp, RegExp]>([
        ['60m', 'the default interval', {}, '$47.86', /teardown tail.*\$5\.25/, /Monitoring logs, 0\.22 GB: \$0\.11/],
        ['120m', 'the default interval', {}, '$53.12', /teardown tail.*\$10\.50/, /Monitoring logs, 0\.22 GB: \$0\.11/],
        [
            '60m',
            'every second',
            { readerMonitoringIntervalSeconds: 1 },
            '$47.99',
            /teardown tail.*\$5\.27/,
            /Monitoring logs, 0\.43 GB: \$0\.22/,
        ],
    ])(
        'prints the itemized worst-case estimate for the fixed six-hour TTL, with a %s teardown allowance and the reader monitored at %s',
        async (allowance, _interval, monitoring, total, tail, logs) => {
            const { controller } = prepare({
                profile: (p) => ({ ...p, ...monitoring, admission: { ...p.admission, teardownAllowance: allowance } }),
            })

            await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(0)

            expect(out.join('\n')).toContain(`Admitted estimate: ${total} of the $200 cap`)
            expect(out.join('\n')).toMatch(/reader at 32 ACU.*\$19\.20/)
            expect(out.join('\n')).toMatch(tail)
            expect(out.join('\n')).toMatch(logs)
        }
    )

    it.each<[string, Setup, number]>([
        ['the production setting when the profile names none', {}, 60],
        ['the interval the profile names', { profile: (p) => ({ ...p, readerMonitoringIntervalSeconds: 5 }) }, 5],
    ])('monitors the reader at %s and the writer every second', async (_, setup, readerInterval) => {
        const { controller } = prepare({ ...setup, env: api.credentials })
        const intervalsOf = async (stackName: string): Promise<Record<string, number>> => {
            const { StackResources } = (await cloud.call([
                'cloudformation',
                'describe-stack-resources',
                '--stack-name',
                stackName,
            ])) as { StackResources: { LogicalResourceId: string; ResourceType: string; PhysicalResourceId: string }[] }
            const instances = StackResources.filter(({ ResourceType }) => ResourceType === 'AWS::RDS::DBInstance')
            const described = await Promise.all(
                instances.map(async ({ LogicalResourceId, PhysicalResourceId }) => {
                    const { DBInstances } = (await cloud.call([
                        'rds',
                        'describe-db-instances',
                        '--db-instance-identifier',
                        PhysicalResourceId,
                    ])) as { DBInstances: { MonitoringInterval: number }[] }
                    return [LogicalResourceId, DBInstances[0].MonitoringInterval] as const
                })
            )
            return Object.fromEntries(described)
        }
        let readerAdded = false
        let atCardStart: Promise<Record<string, number>> | undefined
        cloud.beforeCall('update-stack', () => {
            readerAdded = true
        })
        cloud.beforeCall('send-command', () => {
            if (readerAdded) {
                atCardStart ??= intervalsOf(`scn-${leasedRunId()}`)
            }
        })

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(0)

        expect(await atCardStart).toEqual({ Writer: 1, Reader: readerInterval })
        expect(published()).toMatchObject({ reader_monitoring_interval_seconds: readerInterval })
    })

    it.each<[string, (readerAcu: (typeof PROFILE)['readerAcu']) => object]>([
        ['without a reader idle limit', ({ min, max }) => ({ min, max })],
        ['with a reader idle limit at the reader maximum', (readerAcu) => ({ ...readerAcu, idleMax: readerAcu.max })],
        [
            'with a reader idle limit above the reader maximum',
            (readerAcu) => ({ ...readerAcu, idleMax: readerAcu.max + 0.5 }),
        ],
    ])('runs a card without a failover %s on the host and judges it on its own verdict', async (_story, readerAcu) => {
        const { controller } = prepare({
            profile: (p) => ({ ...p, readerAcu: readerAcu(p.readerAcu) }),
            env: api.credentials,
        })

        await expect(main(['run', profilePath(), 'cyclotron-scale'], controller)).resolves.toBe(0)

        expect(published()).toMatchObject({
            card_id: 'cyclotron-scale',
            status: 'passed',
            t0_at: null,
            reader_acu_at_t0: null,
        })
    })

    const evidenceOf = (runId: string, runnerRunId: string): Record<string, unknown> =>
        parseJSON(cloud.objects.get(`runs/${runId}/evidence/run/${runnerRunId}/scorecard.json`)!) as Record<
            string,
            unknown
        >

    it('puts the override in the manifest read by the host for both runs of a pair', async () => {
        const { controller } = prepare({ cards: { [PAIRED_CARD]: `${pairedCard()}seedable: true\n` } })

        await expect(main(['run', profilePath(), PAIRED_CARD, '--seed', '0'], controller)).resolves.toBe(0)

        const manifest = parseJSON(cloud.objects.get(`runs/${leasedRunId()}/input/manifest.json`)!)
        expect(manifest).toMatchObject({ card: PAIRED_CARD, seed: 0, pair: true })
    })

    it.each([
        ['2', 'seedable: true'],
        ['2.5', 'between 0 and 4294967295'],
        ['4294967296', 'between 0 and 4294967295'],
    ])('refuses seed %s before leasing an ineligible run', async (seed, refusal) => {
        const { controller } = prepare()

        await expect(main(['run', profilePath(), 'cyclotron-scale', '--seed', seed], controller)).resolves.toBe(2)

        expect(err.join('\n')).toContain(refusal)
        expect([...cloud.objects.keys()].filter((key) => key.endsWith('/manifest.json'))).toEqual([])
    })

    it.each([
        ['invalid', 'passed', 'unjudged', 2],
        ['failed', 'invalid', 'open', 2],
        ['failed', 'passed', 'open', 1],
    ])(
        'keeps the exit of the worse run and the attribution of the host when the control is %s and the faulted run %s',
        async (controlStatus, runnerStatus, attribution, exitCode) => {
            const { controller } = prepare({
                cards: { [PAIRED_CARD]: pairedCard() },
                cloud: { card: { exitCode, runnerStatus, controlStatus } },
                env: api.credentials,
            })

            await expect(main(['run', profilePath(), PAIRED_CARD], controller)).resolves.toBe(exitCode)

            const leased = parseJSON(cloud.objects.get(`runs/${leasedRunId()}/input/manifest.json`)!)
            expect(leased).toMatchObject({ pair: true, controlRunId: expect.stringMatching(/^[0-9a-f-]{36}$/) })
            expect(published()).toMatchObject({
                status: runnerStatus,
                pair_role: 'faulted',
                pair_attribution: attribution,
                pair_reason: `the control ${controlStatus}, the faulted run ${runnerStatus}`,
            })
        }
    )

    it.each([
        ['its own times', undefined],
        ['a control that ends a day past the run', '2026-03-03T10:00:00.000Z'],
    ])(
        'publishes the faulted run of a paired card with the attribution, and reads the reader across both runs within the run, with %s',
        async (_story, controlEndedAt) => {
            const { controller } = prepare({
                cards: { [PAIRED_CARD]: pairedCard() },
                cloud: { card: { exitCode: 1, runnerStatus: 'failed', controlEndedAt } },
                env: api.credentials,
            })

            await expect(main(['run', profilePath(), PAIRED_CARD], controller)).resolves.toBe(1)

            expect(published()).toMatchObject({
                status: 'failed',
                status_reason: 'the card ended failed',
                pair_role: 'faulted',
                pair_attribution: 'fault',
            })
            const faulted = evidenceOf(leasedRunId(), leasedRunId())
            const gaps = (published().acu_gaps as string[]).map(Date.parse)
            expect(gaps[0]).toBeLessThan(Date.parse(faulted.startedAt as string) - 60_000)
            expect(Math.max(...gaps)).toBeLessThanOrEqual(Date.parse(String(published().ended_at)))
        }
    )

    it('calls a paired run invalid and the pair unjudged when the controller finds the run invalid', async () => {
        const { controller } = prepare({
            cards: { [PAIRED_CARD]: pairedCard() },
            profile: (p) => ({ ...p, readerAcu: { min: p.readerAcu.min, max: p.readerAcu.max } }),
            cloud: {
                card: { exitCode: 1, runnerStatus: 'failed' },
                liveReaderAcu: { maxima: [1, 1, 1, 1, 1] },
                shortValuesOf: 'Average',
            },
            env: api.credentials,
        })

        await expect(main(['run', profilePath(), PAIRED_CARD], controller)).resolves.toBe(2)

        expect(published()).toMatchObject({ status: 'invalid', pair_attribution: 'unjudged' })
        expect(published().pair_reason).toContain('the cloud run is invalid')
    })

    it.each<[string, FakeCloudOptions['card'], string]>([
        [
            'its control alone, and names why the faulted run did not run',
            { exitCode: 2, controlStatus: 'invalid', pairRoles: ['control'] },
            'the host uploaded 1 runner scorecards, not two: the faulted run did not run: Restart the runner, then run the card again.',
        ],
        [
            'a faulted run and a scorecard of no pair',
            { exitCode: 1, runnerStatus: 'failed', pairRoles: ['faulted', undefined] },
            'not one control and one faulted run',
        ],
        [
            'both runs, with the control under a run id the lease did not mint',
            { exitCode: 1, runnerStatus: 'failed', strayControlRunId: true },
            'not one control and one faulted run',
        ],
    ])('calls a paired run invalid when the host uploaded %s', async (_story, card, reason) => {
        const { controller } = prepare({
            cards: { [PAIRED_CARD]: pairedCard() },
            cloud: { card },
            env: api.credentials,
        })

        await expect(main(['run', profilePath(), PAIRED_CARD], controller)).resolves.toBe(2)

        expect(published()).toMatchObject({ card_id: PAIRED_CARD, status: 'invalid' })
        expect(published().status_reason).toContain(reason)
    })

    it('calls a paired run invalid before it starts the card when the setup left too little of the lease', async () => {
        const { controller } = prepare({
            cards: { [PAIRED_CARD]: pairedCard('90m') },
            cloud: { seed: { takesMs: HOUR_MS } },
            env: api.credentials,
        })

        await expect(main(['run', profilePath(), PAIRED_CARD], controller)).resolves.toBe(2)

        expect(published().status_reason).toContain(`${PAIRED_CARD} runs paired, so it needs two runs of 90m`)
        expect([...cloud.objects.keys()].some((key) => key.endsWith('/evidence/card.log'))).toBe(false)
    })

    it('calls a card without a failover invalid when CloudWatch answers with fewer values than timestamps', async () => {
        const { controller } = prepare({
            profile: (p) => ({ ...p, readerAcu: { min: p.readerAcu.min, max: p.readerAcu.max } }),
            cloud: { liveReaderAcu: { maxima: [1, 1, 1, 1, 1] }, shortValuesOf: 'Average' },
            env: api.credentials,
        })

        await expect(main(['run', profilePath(), 'cyclotron-scale'], controller)).resolves.toBe(2)

        expect(published()).toMatchObject({ card_id: 'cyclotron-scale', status: 'invalid' })
        expect(published().status_reason).toContain('could not read the reader capacity')
    })

    it.each<[string, string | undefined, string, Setup]>([
        ['a card that does not exist', 'no-such-card', 'no-such-card is not a card at commit', {}],
        [
            'a card that exists only in the working tree, not at the run commit',
            'cyclotron-scale',
            'cyclotron-scale is not a card at commit',
            { uncommitted: 'cyclotron-scale' },
        ],
        [
            'a card the runner profile cannot run',
            FAILOVER_CARD,
            `cards/${FAILOVER_CARD}.yaml at ${COMMIT} is not a valid card`,
            { arrange: () => writeFileSync(path.join(dir, 'runner.yaml'), 'name: empty\n') },
        ],
        [
            'a failover card under a cloud profile without the reader idle limit',
            FAILOVER_CARD,
            `${FAILOVER_CARD} fails the reader over, so the cloud profile needs readerAcu.idleMax`,
            { profile: (p) => ({ ...p, readerAcu: { min: p.readerAcu.min, max: p.readerAcu.max } }) },
        ],
        [
            'a card whose failovers disagree on a warm reader',
            FAILOVER_CARD,
            `${FAILOVER_CARD} fails the reader over both with and without warmReader`,
            {
                cards: {
                    [FAILOVER_CARD]: (() => {
                        const card = parse(
                            readFileSync(path.join(__dirname, '..', 'cards', `${FAILOVER_CARD}.yaml`), 'utf8')
                        )
                        const [failover] = card.valves
                        return stringify({
                            ...card,
                            valves: [
                                { ...failover, at: '15m', for: '10m' },
                                { ...failover, dose: { warmReader: true }, at: '40m', for: '10m' },
                            ],
                        })
                    })(),
                },
            },
        ],
        ['a card path, which the run host cannot read', '../cards/cyclotron-scale.yaml', 'card id', {}],
        [
            'a paired card whose control and faulted run do not both fit before the teardown',
            PAIRED_CARD,
            `${PAIRED_CARD} runs paired, so it needs two runs of 200m, each with 2m to converge`,
            { cards: { [PAIRED_CARD]: pairedCard('200m') } },
        ],
        [
            'a paired card whose drives fit before the teardown only without the dev stack start and the time each run needs to reset, seed and upload',
            PAIRED_CARD,
            `${PAIRED_CARD} runs paired, so it needs two runs of 110m`,
            { cards: { [PAIRED_CARD]: pairedCard('110m') } },
        ],
        [
            'a paired card that judges no no_loss',
            PAIRED_CARD,
            `${PAIRED_CARD}: --pair needs a card that applies valves and judges no_loss`,
            {
                cards: {
                    [PAIRED_CARD]: stringify({
                        ...parse(readFileSync(path.join(__dirname, '..', 'cards', 'destination-errors.yaml'), 'utf8')),
                        id: PAIRED_CARD,
                        pair: true,
                        unpaired: undefined,
                    }),
                },
            },
        ],
        [
            'a given run id that is not a UUID',
            FAILOVER_CARD,
            'is not a lowercase UUID v8',
            { env: { SCENARIO_RUN_ID: 'scn-1' } },
        ],
        [
            'a given run id in upper case',
            FAILOVER_CARD,
            'is not a lowercase UUID v8',
            { env: { SCENARIO_RUN_ID: GIVEN_RUN_ID.toUpperCase() } },
        ],
        [
            'a given run id of the v4 kind the harness mints for its own runs',
            FAILOVER_CARD,
            'is not a lowercase UUID v8',
            { env: { SCENARIO_RUN_ID: '0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d' } },
        ],
        [
            'a given run id of another UUID version',
            FAILOVER_CARD,
            'is not a lowercase UUID v8',
            { env: { SCENARIO_RUN_ID: '019a8b2c-3d4e-7f5a-8b6c-7d8e9f0a1b2c' } },
        ],
        [
            'a given v8 run id without the RFC variant',
            FAILOVER_CARD,
            'is not a lowercase UUID v8',
            { env: { SCENARIO_RUN_ID: '0a1b2c3d-4e5f-8a6b-cc7d-9e0f1a2b3c4d' } },
        ],
        ['no card', undefined, 'Usage:', {}],
    ])('refuses %s before it leases anything', async (_story, card, problem, setup) => {
        const { controller } = prepare({ ...setup, env: { ...api.credentials, ...setup.env } })

        await expect(main(['run', profilePath(), ...(card ? [card] : [])], controller)).resolves.toBe(2)

        expect(err.join('\n')).toContain(problem)
        expect(cloud.schedules.size).toBe(0)
        expect([...cloud.objects.keys()]).toEqual([])
    })

    it('leases the run by registering both stack-delete schedules and the private inputs', async () => {
        const { controller } = prepare()

        const runId = await leaseAt(T, controller)

        expect(cloud.schedules.size).toBe(2)
        for (const { target } of cloud.schedules.values()) {
            expect(target).toEqual({
                Arn: 'arn:aws:scheduler:::aws-sdk:cloudformation:deleteStack',
                RoleArn: PROFILE.baseline.schedulerRole,
                Input: JSON.stringify({ StackName: `scn-${runId}` }),
            })
        }
        expect(schedulesFor(runId)).toEqual(['at(2026-03-02T16:00:00)', 'at(2026-03-02T17:00:00)'])
        const manifest = parseJSON(cloud.objects.get(`runs/${runId}/manifest.json`)!)
        expect(manifest).toMatchObject({
            runId,
            owner: OWNER,
            commit: COMMIT,
            expiresAt: '2026-03-02T16:00:00.000Z',
            readerIdleMaxAcu: PROFILE.readerAcu.idleMax,
        })
        expect(cloud.objects.get(`runs/${runId}/input/manifest.json`)).toEqual(
            cloud.objects.get(`runs/${runId}/manifest.json`)
        )
        for (const [file, local] of [
            ['cloud-profile.yaml', profilePath()],
            ['runner-profile.yaml', path.join(dir, 'runner.yaml')],
        ]) {
            const uploaded = cloud.objects.get(`runs/${runId}/input/${file}`)!
            expect(uploaded).toEqual(readFileSync(local, 'utf8'))
            expect(manifest.inputs[file]).toEqual(sha256(uploaded))
        }
    })

    it.each<[string, (fake: FakeCloud) => void]>([
        ['the second schedule fails', (fake) => fake.failOnCall('create-schedule', 2)],
        ['the second schedule is made but its answer is lost', (fake) => fake.loseResponseOf('create-schedule', 2)],
    ])('deletes the schedules it made and names the run when %s', async (_story, arrange) => {
        const { controller } = prepare()
        arrange(cloud)

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(2)

        expect(cloud.schedules.size).toBe(0)
        const runId = [...cloud.objects.keys()]
            .map((key) => /^runs\/([^/]+)\/manifest\.json$/.exec(key)?.[1])
            .find(Boolean)
        expect(err.join('\n')).toContain(`Run ${runId} was not leased`)
    })

    it.each<[string, NodeJS.ProcessEnv, unknown]>([
        [
            'a new run id, on a CLI without create-only writes',
            {},
            expect.stringMatching(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/),
        ],
        ['the run id its caller gives', { SCENARIO_RUN_ID: GIVEN_RUN_ID }, GIVEN_RUN_ID],
    ])('runs under %s and releases the lease when the run ends', async (_story, env, expected) => {
        const { controller } = prepare({ env: { ...env, SCENARIO_PUBLISH_IN_WORKFLOW: '1' } })
        if (env.SCENARIO_RUN_ID === undefined) {
            cloud.failWhen('put-object', (args) => args.includes('--if-none-match'), 'UnknownOption')
        }

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(0)

        const runId = leasedRunId()
        expect(runId).toEqual(expected)
        expect([...cloud.objects.keys()]).toEqual(
            expect.arrayContaining([
                `runs/${runId}/input/manifest.json`,
                ...loadRunInputs(profilePath()).inputs.map(({ file }) => `runs/${runId}/input/${file}`),
            ])
        )
        expect(parseJSON(cloud.objects.get(`runs/${runId}/manifest.json`)!)).toMatchObject({
            runId,
            stackName: `scn-${runId}`,
        })
        expect(new Set(cloud.resources.map(({ runTag }) => runTag).filter(Boolean))).toEqual(new Set([runId]))
        expect(released(runId)).toBe(1)
        expect(cloud.schedules.size).toBe(0)
        expect(cloud.deleteStackRequests).toEqual([])
    })

    it('refuses a second lease on a given run id, and leaves the first lease as it was', async () => {
        const { controller } = prepare({ env: { ...api.credentials, SCENARIO_RUN_ID: GIVEN_RUN_ID } })
        await leaseAt(T, controller)
        const objects = new Map(cloud.objects)
        const schedules = schedulesFor(GIVEN_RUN_ID)
        now = new Date(T.getTime() + 60 * 60 * 1000)

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(2)

        expect(err.join('\n')).toContain(`Run ${GIVEN_RUN_ID} already has a manifest`)
        expect(cloud.objects).toEqual(objects)
        expect(schedulesFor(GIVEN_RUN_ID)).toEqual(schedules)
        expect(cloud.stacks.size).toBe(0)
    })

    it('ships the alert files with checksums and includes their contents in the cloud runner fingerprint', async () => {
        const rules = 'groups: []\n'
        const labels = 'labels: {}\n'
        const input = `runs/${GIVEN_RUN_ID}/input`
        mkdirSync(path.join(dir, 'alerts'))
        const runWithAlerts = async (rules: string, labels: string): Promise<unknown> => {
            now = T
            api.captured.length = 0
            const { controller } = prepare({ env: { ...api.credentials, SCENARIO_RUN_ID: GIVEN_RUN_ID } })
            writeFileSync(
                path.join(dir, 'runner.yaml'),
                `${RUNNER_PROFILE}\nalerts:\n  rules: alerts/rules.yaml\n  labels: alerts/labels.yaml\n`
            )
            writeFileSync(path.join(dir, 'alerts/rules.yaml'), rules)
            writeFileSync(path.join(dir, 'alerts/labels.yaml'), labels)
            await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(0)
            return published().runner_profile_hash
        }

        const original = await runWithAlerts(rules, labels)

        expect(cloud.objects.get(`${input}/alerts/rules.yaml`)).toBe(rules)
        expect(cloud.objects.get(`${input}/alerts/labels.yaml`)).toBe(labels)
        expect(parseJSON(cloud.objects.get(`${input}/manifest.json`)!)).toMatchObject({
            inputs: { 'alerts/rules.yaml': sha256(rules), 'alerts/labels.yaml': sha256(labels) },
        })
        expect(await runWithAlerts('groups: []\n\n', labels)).not.toBe(original)
        expect(await runWithAlerts(rules, 'labels: {}\n\n')).not.toBe(original)
    })

    it.each<[string, (fake: FakeCloud) => void]>([
        ['holds both schedules', () => undefined],
        [
            'holds only the retry schedule, after the expiry fired',
            (fake) => fake.schedules.delete(`scn-${GIVEN_RUN_ID}-expiry`),
        ],
    ])(
        "keeps the first run's schedules when a lease of its id in another evidence bucket fails, while the first run %s",
        async (_story, arrange) => {
            const { controller } = prepare({ env: { ...api.credentials, SCENARIO_RUN_ID: GIVEN_RUN_ID } })
            await leaseAt(T, controller)
            arrange(cloud)
            const schedules = schedulesFor(GIVEN_RUN_ID)
            cloud.objects.clear()
            now = new Date(T.getTime() + 60 * 60 * 1000)

            await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.not.toBe(0)

            expect(err.join('\n')).toContain(`Run ${GIVEN_RUN_ID} was not leased`)
            expect(schedulesFor(GIVEN_RUN_ID)).toEqual(schedules)
            expect(cloud.stacks.size).toBe(0)
        }
    )

    it('runs on the profile the account pin checked, even when the file changes during the identity check', async () => {
        const { controller } = prepare()
        const call = cloud.call.bind(cloud)
        cloud.call = async (args) => {
            const result = await call(args)
            if (args.join(' ') === 'sts get-caller-identity') {
                writeFileSync(profilePath(), stringify({ ...PROFILE, account: OTHER_ACCOUNT }))
            }
            return result
        }

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(0)

        const manifest = parseJSON(cloud.objects.get(`runs/${leasedRunId()}/input/manifest.json`)!)
        expect(manifest.account).toEqual(PROFILE.account)
    })

    it('reads the profile inputs once, so the uploads match the admitted hashes', async () => {
        const { controller } = prepare()
        const onMaster = controller.origin.onMaster
        controller.origin.onMaster = (commit) => {
            writeFileSync(path.join(dir, 'runner.yaml'), 'edited: during admission\n')
            return onMaster(commit)
        }

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(0)

        const runId = leasedRunId()
        const manifest = parseJSON(cloud.objects.get(`runs/${runId}/input/manifest.json`)!)
        const uploaded = cloud.objects.get(`runs/${runId}/input/runner-profile.yaml`)!
        expect(uploaded).not.toContain('edited')
        expect(sha256(uploaded)).toEqual(manifest.inputs['runner-profile.yaml'])
    })

    it.each<[string, Setup, string]>([
        [
            'an estimate over the cap',
            {
                profile: (p) => ({
                    ...p,
                    admission: { ...p.admission, rates: { ...p.admission.rates, writerPerHour: 30 } },
                }),
            },
            'over the $200 cap',
        ],
        ['an identity outside the profile account', { cloud: { account: '111111111111' } }, 'account 111111111111'],
        ['a commit that is not on master', { onMaster: false }, COMMIT],
        [
            'a cap other than the fixed one',
            { profile: (p) => ({ ...p, admission: { ...p.admission, capUsd: 300 } }) },
            'admission.capUsd',
        ],
        [
            'a TTL other than the fixed one',
            { profile: (p) => ({ ...p, admission: { ...p.admission, ttlHours: 12 } }) },
            'admission.ttlHours',
        ],
        ['a region other than us-east-1', { profile: (p) => ({ ...p, region: 'eu-west-1' }) }, 'region'],
        [
            'a runner profile given as an absolute path',
            { profile: (p) => ({ ...p, runnerProfile: path.join(dir, 'runner.yaml') }) },
            'runnerProfile',
        ],
        [
            'a runner profile path through another directory',
            { profile: (p) => ({ ...p, runnerProfile: 'nested/../runner.yaml' }) },
            'runnerProfile',
        ],
        [
            'a launch template version CloudFormation does not resolve',
            { profile: (p) => ({ ...p, baseline: { ...p.baseline, hostLaunchTemplateVersion: '$Latest' } }) },
            'baseline.hostLaunchTemplateVersion',
        ],
        [
            'a reader idle limit below the reader minimum',
            { profile: (p) => ({ ...p, readerAcu: { ...p.readerAcu, idleMax: 0.5 } }) },
            'readerAcu.idleMax',
        ],
        [
            'a reader idle limit above the reader maximum',
            { profile: (p) => ({ ...p, readerAcu: { ...p.readerAcu, idleMax: p.readerAcu.max + 0.5 } }) },
            'readerAcu.idleMax',
        ],
        [
            'a reader idle limit at the reader maximum',
            { profile: (p) => ({ ...p, readerAcu: { ...p.readerAcu, idleMax: p.readerAcu.max } }) },
            'readerAcu.idleMax',
        ],
        [
            'a pooler image not pinned by digest',
            { profile: (p) => ({ ...p, pooler: { ...p.pooler, image: 'registry.example.com/pgbouncer:1' } }) },
            'pooler.image',
        ],
        [
            'a pooler setting the host owns',
            {
                profile: (p) => ({
                    ...p,
                    pooler: { ...p.pooler, settings: { ...p.pooler.settings, listen_port: 5432 } },
                }),
            },
            'pooler.settings',
        ],
        [
            'a reader monitoring interval RDS does not offer',
            { profile: (p) => ({ ...p, readerMonitoringIntervalSeconds: 2 }) },
            'readerMonitoringIntervalSeconds',
        ],
        [
            'a pooler setting that spans lines',
            {
                profile: (p) => ({
                    ...p,
                    pooler: { ...p.pooler, settings: { ...p.pooler.settings, pool_mode: 'session\nlisten_port = 1' } },
                }),
            },
            'pooler.settings',
        ],
    ])('refuses %s before it writes anything', async (_, setup, reason) => {
        const { controller } = prepare(setup)

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(2)

        expect(err.join('\n')).toContain(reason)
        expect(cloud.objects.size).toBe(0)
        expect(cloud.schedules.size).toBe(0)
    })

    const PERSON_ROLE = 'AWSReservedSSO_administrators_0123456789abcdef'

    const CONTROLLER = 'the scenario-run-controller role'
    const MISMATCH = `account ${OTHER_ACCOUNT}, and the profile names 222222222222`

    it.each<[string, string, string, string, string, (runId: string) => string[]]>([
        ['run', PERSON_ROLE, 'person', OTHER_ACCOUNT, CONTROLLER, () => ['run', profilePath(), FAILOVER_CARD]],
        [
            'cleanup <run id>',
            PERSON_ROLE,
            'person',
            OTHER_ACCOUNT,
            CONTROLLER,
            (runId) => ['cleanup', profilePath(), runId],
        ],
        [
            'run',
            'scenario-run-controller-copy',
            'person',
            OTHER_ACCOUNT,
            CONTROLLER,
            () => ['run', profilePath(), FAILOVER_CARD],
        ],
        [
            'run',
            PERSON_ROLE,
            'scenario-run-controller',
            OTHER_ACCOUNT,
            CONTROLLER,
            () => ['run', profilePath(), FAILOVER_CARD],
        ],
        [
            'cleanup <run id>',
            'scenario-run-controller',
            'person',
            '222222222222',
            MISMATCH,
            (runId) => ['cleanup', profilePath(), runId],
        ],
    ])(
        'refuses to %s as role %s with session %s for a profile naming account %s',
        async (_, role, session, profileAccount, reason, argv) => {
            const { controller } = prepare({
                profile: (p) => ({ ...p, account: profileAccount }),
                cloud: { account: OTHER_ACCOUNT },
            })
            const runId = await leaseAt(T, controller)
            cloud.role = role
            cloud.session = session
            now = new Date(T.getTime() + 6.5 * HOUR_MS)
            await cloud.call(['sts', 'get-caller-identity'])
            const objects = new Map(cloud.objects)
            const schedules = new Map(cloud.schedules)

            await expect(main(argv(runId), controller)).resolves.toBe(2)

            expect(err.join('\n')).toContain(reason)
            expect(cloud.objects).toEqual(objects)
            expect(cloud.schedules).toEqual(schedules)
            expect(released(runId)).toBe(0)
        }
    )

    it.each<[string, number, Record<string, number>, string, number]>([
        ['refuses a run far over the cap', 30, {}, '$250.86', 2],
        ['admits a run just under the cap with the reader at the default interval', 22.72, {}, '$199.90', 0],
        [
            'refuses the same run when its reader is monitored every second',
            22.72,
            { readerMonitoringIntervalSeconds: 1 },
            '$200.03',
            2,
        ],
    ])('prints the estimate and %s', async (_, writerPerHour, monitoring, total, exitCode) => {
        const { controller } = prepare({
            profile: (p) => ({
                ...p,
                ...monitoring,
                admission: { ...p.admission, rates: { ...p.admission.rates, writerPerHour } },
            }),
        })

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(exitCode)

        expect(out.join('\n')).toContain(`Admitted estimate: ${total} of the $200 cap`)
        expect(err.join('\n').includes('The admitted estimate is over the $200 cap.')).toBe(exitCode === 2)
    })

    it.each<[string, () => void]>([
        ['after the runner profile is gone', () => rmSync(path.join(dir, 'runner.yaml'))],
        [
            'after its idle limit was edited to a negative value, below the reader minimum',
            () =>
                writeFileSync(
                    profilePath(),
                    stringify({ ...PROFILE, readerAcu: { ...PROFILE.readerAcu, idleMax: -0.5 } })
                ),
        ],
    ])('cleans up with only the cloud profile, %s', async (_, edit) => {
        const { controller } = prepare()
        const runId = await leaseAt(T, controller)
        edit()

        await expect(main(['cleanup', profilePath(), runId], controller)).resolves.toBe(0)

        expect(released(runId)).toBe(1)
    })

    it('cleanup <run id> releases a live lease without publishing credentials', async () => {
        const { controller } = prepare({ env: {} })
        const runId = await leaseAt(T, controller)
        now = new Date(T.getTime() + HOUR_MS)

        await expect(main(['cleanup', profilePath(), runId], controller)).resolves.toBe(0)

        expect(released(runId)).toBe(1)
        expect(cloud.schedules.size).toBe(0)
    })

    it('refuses cleanup of a run id with no manifest', async () => {
        const { controller } = prepare()

        await expect(main(['cleanup', profilePath(), 'not-a-run'], controller)).resolves.toBe(2)

        expect(err.join('\n')).toContain('not-a-run')
    })

    it.each<[string, (other: string) => Record<string, unknown>]>([
        ['schedules', (other) => ({ schedules: [`scn-${other}-expiry`, `scn-${other}-expiry-retry`] })],
        ['stack', (other) => ({ stackName: `scn-${other}` })],
        ['run id', (other) => ({ runId: other })],
    ])("refuses to clean up a run whose manifest names another run's %s", async (_, swap) => {
        const { controller } = prepare()
        const runId = await leaseAt(T, controller)
        const other = await leaseAt(T, controller)
        const key = `runs/${runId}/manifest.json`
        cloud.objects.set(key, JSON.stringify({ ...parseJSON(cloud.objects.get(key)!), ...swap(other) }))

        await expect(main(['cleanup', profilePath(), runId], controller)).resolves.toBe(2)

        expect(err.join('\n')).toContain(runId)
        expect(released(runId)).toBe(0)
        expect(schedulesFor(other)).toHaveLength(2)
    })

    it('refuses to clean up a run id that is not a UUID', async () => {
        const { controller } = prepare()
        const runId = "x'; touch /tmp/scenario-owned; '"
        const stackName = `scn-${runId}`
        const manifest = {
            runId,
            stackName,
            schedules: [`${stackName}-expiry`, `${stackName}-expiry-retry`],
            expiresAt: T.toISOString(),
        }
        cloud.objects.set(`runs/${runId}/manifest.json`, JSON.stringify(manifest))
        cloud.objects.set(`runs/${runId}/host/started`, '{}')

        await expect(main(['cleanup', profilePath(), runId], controller)).resolves.toBe(2)

        expect([...cloud.objects.keys()].filter((key) => key.includes('/receipts/'))).toEqual([])
    })

    it('gives up within minutes on a host whose SSM agent never takes a command', async () => {
        const { controller } = prepare({ cloud: { agent: 'offline' } })
        let sentAt: number | undefined
        let deletedAt: number | undefined
        cloud.beforeCall('send-command', () => {
            sentAt ??= now.getTime()
        })
        cloud.beforeCall('delete-stack', () => {
            deletedAt ??= now.getTime()
        })

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(2)

        expect(err.join('\n')).toContain('did not take the command')
        expect(deletedAt! - sentAt!).toBeLessThan(HOUR_MS / 12)
        expect(cloud.billable()).toEqual([])
    })

    it.each<[string, (fake: FakeCloud) => void]>([
        ['', () => undefined],
        [
            ', retrying a resource read that fails during teardown',
            (fake) => fake.failOnCall('describe-db-instances', 1),
        ],
        [
            ', judging an untyped tagged resource gone once its tag listing drops it',
            (fake) => fake.untyped.push('arn:aws:rds:us-east-1:000000000000:cluster-auto-backup:cab-0'),
        ],
        [', retrying a delete-stack that fails once', (fake) => fake.failOnCall('delete-stack')],
        [', listing the tagged resources again after a failed listing', (fake) => fake.failOnCall('get-resources', 2)],
        [
            ', keeping its host when the image parameter moves',
            (fake) => fake.beforeCall('update-stack', () => fake.parameterStore.set('/test/ubuntu/ami-id', 'ami-0b')),
        ],
    ])('creates the run stack, adds the reader, and leaves nothing billing%s', async (_, arrange) => {
        const { controller } = prepare()
        arrange(cloud)

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(0)

        const runId = leasedRunId()
        expect(cloud.resources.filter(({ type }) => type === 'AWS::EC2::Instance')).toHaveLength(1)
        expect(cloud.resources.map(({ type, id }) => `${type} ${id}`)).toContain(
            `AWS::RDS::DBInstance scn-${runId}-reader`
        )
        expect(cloud.billable()).toEqual([])
        expect(cloud.schedules.size).toBe(0)
        expect(lastReceipt(runId)).toMatchObject({ runId, clean: true })
    })

    it.each([
        ['create-stack', 'fails', 1],
        ['create-stack', 'loses its response', 1],
        ['describe-stacks', 'fails', 1],
        ['update-stack', 'fails', 1],
        ['describe-stacks', 'fails', 3],
    ])('tears everything down when %s %s (call %d)', async (operation, how, nth) => {
        const { controller } = prepare()
        if (how === 'fails') {
            cloud.failOnCall(operation, nth)
        } else {
            cloud.loseResponseOf(operation, nth)
        }

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(2)

        expect(cloud.billable()).toEqual([])
        expect(cloud.schedules.size).toBe(0)
        expect(released(leasedRunId())).toBe(1)
    })

    it.each<[string, Setup, string]>([
        ['the host writes its failed marker', { cloud: { host: 'failed' } }, 'host/bootstrap.log'],
        ['the host misses its bootstrap deadline', { cloud: { host: 'silent' } }, 'not ready within 30m'],
        ['the host halts before it can report', { cloud: { host: 'halted' } }, 'terminated before it reported'],
        [
            'the host stays silent until the lease expires',
            {
                cloud: { host: 'silent' },
                profile: (p) => ({ ...p, host: { ...p.host, bootstrapDeadline: '720m' } }),
            },
            'only its teardown allowance',
        ],
        ['the stack rolls back its creation', { cloud: { rollsBack: 'create' } }, 'not CREATE_COMPLETE'],
        [
            'the baseline denies a host from another launch template',
            { profile: (p) => ({ ...p, baseline: { ...p.baseline, hostLaunchTemplateId: 'lt-0000000000000000b' } }) },
            'not CREATE_COMPLETE',
        ],
        ['the stack rolls back the reader', { cloud: { rollsBack: 'update' } }, 'not UPDATE_COMPLETE'],
        ['the seed refuses its footprint', { cloud: { seed: { exitCode: 1 } } }, 'host/prepare.log'],
        ['the seed outlasts the lease', { cloud: { seed: { takesMs: 10 * HOUR_MS } } }, 'TimedOut'],
        ['the card outlasts the lease', { cloud: { card: { takesMs: 10 * HOUR_MS } } }, 'did not finish by'],
        [
            'the card reports an exit code the runner never uses',
            { cloud: { card: { exitCode: 7 } } },
            'without a runner exit',
        ],
        [
            'the card cannot upload its evidence',
            { cloud: { card: { uploadFails: true } } },
            'did not upload its evidence',
        ],
        [
            'the card dies without reporting done',
            { cloud: { card: { diesAfterMs: HOUR_MS / 2 } } },
            'stopped without reporting',
        ],
    ])('makes the run invalid and tears down when %s', async (_, setup, reason) => {
        const { controller } = prepare({ ...setup, env: { ...setup.env, ...api.credentials } })

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(2)

        expect(err.join('\n')).toContain(reason)
        expect(published()).toMatchObject({ run_id: leasedRunId(), origin: 'cloud-manual', status: 'invalid' })
        expect(published().status_reason).toContain(reason)
        expect(cloud.deleteStackRequests).toEqual([])
        expect(cloud.billable()).toEqual([])
        expect(cloud.schedules.size).toBe(0)
    })

    it.each<[string, Partial<FakeCloudOptions>, number]>([
        ['passes', {}, 0],
        ['fails', { card: { exitCode: 1 } }, 1],
        ['cannot write its scorecard', { card: { exitCode: 3 } }, 3],
        ['passes while its liveness probes are lost', { probe: 'lost' }, 0],
        ['passes while its liveness probes time out', { probe: 'timedOut' }, 0],
    ])('seeds before it adds the reader, and exits as the card does when it %s', async (_, options, exitCode) => {
        const { controller } = prepare({ cloud: options, env: api.credentials })
        let doneAt: number | undefined
        let deletedAt: number | undefined
        onSleep = () => {
            if (doneAt === undefined && [...cloud.objects.keys()].some((key) => key.endsWith('/host/done'))) {
                doneAt = now.getTime()
            }
        }
        cloud.beforeCall('delete-stack', () => {
            deletedAt ??= now.getTime()
        })

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(exitCode)

        const runId = leasedRunId()
        expect(deletedAt! - doneAt!).toBeLessThan(HOUR_MS / 6)
        expect(cloud.resources.find(({ logicalId }) => logicalId === 'Reader')).toMatchObject({ seeded: true })
        expect(parseJSON(cloud.objects.get(`runs/${runId}/host/done`)!)).toMatchObject({ exitCode })
        expect(cloud.objects.has(`runs/${runId}/evidence/SHA256SUMS`)).toBe(true)
        expect(cloud.billable()).toEqual([])
        expect(published()).toMatchObject({ run_id: runId, status: exitCode === 1 ? 'failed' : 'passed' })
    })

    it.each<[string, Partial<FakeCloudOptions>, (fake: FakeCloud) => void, boolean]>([
        ['it is interrupted while the card runs', {}, () => undefined, true],
        ['the card ignores the stop', { card: { ignoresStop: true } }, () => undefined, false],
        [
            'the card spends its whole fail-back budget cleaning up',
            { card: { stopTakesMs: FAILOVER_RELEASE_WITHIN_MS + 60_000 } },
            () => undefined,
            true,
        ],
        [
            'the card cleans up until just before systemd would kill it',
            { card: { stopTakesMs: STOP_TIMEOUT_S * 1000 - 1000 } },
            () => undefined,
            true,
        ],
        [
            'the stop command fails',
            {},
            (fake) => fake.failWhen('send-command', (args) => args.some((arg) => arg.includes('systemctl stop'))),
            false,
        ],
    ])('stops the card, then deletes the stack, when %s', async (_, options, arrange, uploaded) => {
        const { controller } = prepare({ cloud: options })
        arrange(cloud)
        let startedAt: number | undefined
        let interruptedAt: number | undefined
        let evidenceAtDelete: boolean | undefined
        let deletedAt: number | undefined
        onSleep = () => {
            if (startedAt === undefined && [...cloud.objects.keys()].some((key) => key.endsWith('/host/started'))) {
                startedAt = now.getTime()
            }
            if (interruptedAt === undefined && startedAt !== undefined && now.getTime() - startedAt >= HOUR_MS / 6) {
                interruptedAt = now.getTime()
                interrupt?.()
            }
        }
        cloud.beforeCall('delete-stack', () => {
            deletedAt ??= now.getTime()
            evidenceAtDelete ??= cloud.objects.has(`runs/${leasedRunId()}/evidence/SHA256SUMS`)
        })

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(2)

        expect(evidenceAtDelete).toBe(uploaded)
        expect(err.join('\n').includes('did not finish cleanly')).toBe(!uploaded)
        expect(deletedAt! - interruptedAt!).toBeLessThan(STOP_WAIT_MS + POLL_MS)
        expect(cloud.billable()).toEqual([])
        expect(cloud.schedules.size).toBe(0)
    })

    it('tears down at once when interrupted while it waits for the host', async () => {
        const { controller } = prepare({ cloud: { host: 'silent' } })
        let interruptedAt: number | undefined
        let deletedAt: number | undefined
        onSleep = () => {
            const created = [...cloud.stacks.values()].some(({ status }) => status === 'CREATE_COMPLETE')
            if (created && interruptedAt === undefined) {
                interruptedAt = now.getTime()
                interrupt?.()
            }
        }
        cloud.beforeCall('delete-stack', () => {
            deletedAt ??= now.getTime()
        })

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(2)

        expect(deletedAt! - interruptedAt!).toBeLessThan(60_000)
        expect(cloud.billable()).toEqual([])
        expect(cloud.schedules.size).toBe(0)
    })

    it.each<[string, string, () => boolean, number]>([
        ['as it resolves the host image', 'get-parameter', () => true, HOUR_MS / 6],
        ['as the host reports ready', 'list-objects-v2', () => true, HOUR_MS / 6],
    ])('creates nothing more when interrupted %s', async (_, operation, due, within) => {
        const { controller } = prepare()
        let createdBefore: number | undefined
        let interruptedAt: number | undefined
        cloud.beforeCall(operation, () => {
            if (interrupt && createdBefore === undefined && due()) {
                createdBefore = cloud.resources.length
                interruptedAt = now.getTime()
                interrupt()
            }
        })

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(2)

        expect(cloud.resources).toHaveLength(createdBefore!)
        expect(cloud.billable()).toEqual([])
        expect(now.getTime() - interruptedAt!).toBeLessThan(within)
    })

    it.each<[string, (interruptAt: (status: string) => () => void) => void]>([
        ['while the reader is added', (interruptAt) => (onSleep = interruptAt('UPDATE_IN_PROGRESS'))],
        [
            'as the reader update reports complete',
            (interruptAt) => cloud.beforeCall('describe-stacks', interruptAt('UPDATE_COMPLETE')),
        ],
    ])('tears down and exits invalid when interrupted %s', async (_, arrange) => {
        const { controller } = prepare()
        let interrupted = false
        arrange((status) => () => {
            if (!interrupted && [...cloud.stacks.values()].some((stack) => stack.status === status)) {
                interrupted = true
                interrupt?.()
            }
        })

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(2)

        expect(cloud.billable()).toEqual([])
        expect(cloud.schedules.size).toBe(0)
    })

    it.each<[string, string, () => boolean, string, boolean]>([
        ['create the stack after it reads the host image', 'get-parameter', () => true, 'too soon to create', false],
        ['seed the backlog', 'list-objects-v2', () => cloud.stacks.size > 0, 'too soon to seed the backlog', false],
        ['add the reader', 'get-command-invocation', () => true, 'too soon to add the reader', false],
        ['start the card', 'update-stack', () => true, 'too soon to start the card', true],
    ])('does not %s once the lease is too close to expiry', async (_, operation, ready, reason, readerAdded) => {
        const { controller } = prepare()
        let jumped = false
        cloud.beforeCall(operation, () => {
            if (!jumped && cloud.schedules.size === 2 && ready()) {
                jumped = true
                now = new Date(now.getTime() + 5.5 * HOUR_MS)
            }
        })

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(2)

        expect(err.join('\n')).toContain(reason)
        expect(cloud.resources.some(({ id }) => id.endsWith('-reader'))).toBe(readerAdded)
        expect([...cloud.objects.keys()].some((key) => key.endsWith('/host/started'))).toBe(false)
        expect(cloud.billable()).toEqual([])
    })

    it.each<[string, Partial<FakeCloudOptions>, (fake: FakeCloud) => void, (fake: FakeCloud) => void]>([
        ['the stack will not delete', { deleteFailures: 2 }, () => undefined, () => undefined],
        [
            'the stack will not delete, and EC2 cannot find the host during cleanup',
            { deleteFailures: 2 },
            () => undefined,
            (fake) => fake.failWhen('describe-instances', () => true, 'InvalidInstanceID.NotFound'),
        ],
        ['deleting the stack fails', {}, (fake) => fake.failOnCall('delete-stack', 1, Infinity), () => undefined],
        [
            'deleting the stack fails before its creation reports back',
            {},
            (fake) => {
                fake.loseResponseOf('create-stack')
                fake.failOnCall('delete-stack', 1, Infinity)
            },
            () => undefined,
        ],
    ])(
        'keeps the schedules and exits non-zero when %s, then cleanup finishes it',
        async (_, options, arrange, beforeCleanup) => {
            const { controller } = prepare({ cloud: options })
            arrange(cloud)

            await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(2)

            const runId = leasedRunId()
            expect(cloud.billable()).not.toEqual([])
            expect(cloud.schedules.size).toBe(2)
            expect(err.join('\n')).toContain(`cleanup <cloud profile> ${runId}`)
            expect(lastReceipt(runId)).toMatchObject({ clean: false })

            cloud.heal()
            beforeCleanup(cloud)
            const cleanupStartedAt = now.getTime()
            await expect(main(['cleanup', profilePath(), runId], controller)).resolves.toBe(0)

            expect(cloud.billable()).toEqual([])
            expect(cloud.schedules.size).toBe(0)
            expect(now.getTime() - cleanupStartedAt).toBeLessThan(HOUR_MS / 6)
        }
    )

    it.each<[string, (fake: FakeCloud) => void, string]>([
        ['it cannot list what the run created', (fake) => fake.failOnCall('get-resources', 1), 'could not list'],
        ['releasing the lease fails', (fake) => fake.failOnCall('delete-schedule', 2), 'releasing its lease failed'],
    ])('deletes the stack but keeps a schedule and names the cleanup when %s', async (_, arrange, reason) => {
        const { controller } = prepare()
        arrange(cloud)

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(2)

        const runId = leasedRunId()
        expect(cloud.billable()).toEqual([])
        expect(cloud.schedules.size).toBeGreaterThan(0)
        expect(err.join('\n')).toContain(reason)
        expect(err.join('\n')).toContain(`cleanup <cloud profile> ${runId}`)

        cloud.heal()
        await expect(main(['cleanup', profilePath(), runId], controller)).resolves.toBe(0)

        expect(cloud.billable()).toEqual([])
        expect(cloud.schedules.size).toBe(0)
    })

    it.each<[string, string, (fake: FakeCloud) => void, (fake: FakeCloud) => void]>([
        ['AWS::EC2::Volume', '', () => undefined, () => undefined],
        [
            'AWS::EC2::Volume',
            ', even when the run could not record its host volumes when the stack was created',
            (fake) => {
                let failed = false
                fake.failWhen('put-object', (args) => {
                    const recording = !failed && args.some((arg) => arg.includes('/host-volumes'))
                    failed ||= recording
                    return recording
                })
            },
            () => undefined,
        ],
        ['AWS::SecretsManager::Secret', '', () => undefined, () => undefined],
        [
            'AWS::SecretsManager::Secret',
            ', even when listing the cluster snapshots fails',
            (fake) => fake.failOnCall('describe-db-cluster-snapshots', 1),
            () => undefined,
        ],
        [
            'AWS::SecretsManager::Secret',
            ', even when the run stops while the stack is created',
            (fake) => {
                onSleep = () => {
                    if (fake.resources.length > 0) {
                        interrupt?.()
                    }
                }
            },
            () => undefined,
        ],
        ['AWS::RDS::DBClusterAutomatedBackup', '', () => undefined, () => undefined],
        ['AWS::RDS::DBClusterSnapshot', '', () => undefined, () => undefined],
        [
            'AWS::RDS::DBClusterAutomatedBackup',
            ', even when the run cannot read the live cluster',
            (fake) => fake.failWhen('describe-db-clusters', () => fake.schedules.size > 0),
            (fake) => fake.heal(),
        ],
    ])('keeps the schedules and names a %s that outlives the stack%s', async (type, _, beforeRun, beforeCleanup) => {
        const { controller } = prepare({ cloud: { outlives: [type] } })
        beforeRun(cloud)

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(2)

        const left = cloud.billable().filter((resource) => resource.startsWith(type))
        expect(left).toHaveLength(1)
        expect(err.join('\n')).toContain(`- ${left[0]}`)
        expect(cloud.schedules.size).toBe(2)

        beforeCleanup(cloud)
        await expect(main(['cleanup', profilePath(), leasedRunId()], controller)).resolves.toBe(2)
        await expect(main(['cleanup', profilePath(), leasedRunId()], controller)).resolves.toBe(2)

        expect(cloud.schedules.size).toBe(2)
    })

    it('names a host volume that outlives the stack in a cleanup after a teardown that saved no receipt', async () => {
        const { controller } = prepare({ cloud: { outlives: ['AWS::EC2::Volume'] } })
        cloud.failWhen('put-object', (args) => args.some((arg) => arg.includes('/receipts/')))
        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(2)
        cloud.heal()
        err.length = 0

        await expect(main(['cleanup', profilePath(), leasedRunId()], controller)).resolves.toBe(2)

        const [volume] = cloud.billable()
        expect(volume).toMatch(/^AWS::EC2::Volume /)
        expect(err.join('\n')).toContain(`- ${volume}`)
        expect(cloud.schedules.size).toBe(2)
    })

    it.each<[string, (fake: FakeCloud) => void]>([
        ['', () => undefined],
        [
            ', even when EC2 forgets its host once the stack is deleted',
            (fake) => fake.failWhen('describe-instances', () => fake.stacks.size === 0, 'InvalidInstanceID.NotFound'),
        ],
    ])(
        'tears a run down clean when it cannot record its host volumes but they go with the stack%s',
        async (_, forget) => {
            const { controller } = prepare({ env: api.credentials })
            cloud.failWhen('put-object', (args) => args.some((arg) => arg.includes('/host-volumes')))
            forget(cloud)

            await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(2)

            expect(cloud.billable()).toEqual([])
            expect(cloud.schedules.size).toBe(0)
            expect(published()).toMatchObject({ teardown_clean: true, teardown_leftovers: [] })
        }
    )

    it('tears a run down clean when EC2 forgets its host once the stack is deleted', async () => {
        const { controller } = prepare({ env: api.credentials })
        cloud.failWhen('describe-instances', () => cloud.stacks.size === 0, 'InvalidInstanceID.NotFound')

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(0)

        expect(cloud.schedules.size).toBe(0)
        expect(published()).toMatchObject({ teardown_clean: true, teardown_leftovers: [] })
    })

    it('keeps the schedules when EC2 cannot find a host whose volumes the run never recorded', async () => {
        const { controller } = prepare({ cloud: { outlives: ['AWS::EC2::Volume'] } })
        cloud.failWhen('describe-instances', () => cloud.stacks.size > 0, 'InvalidInstanceID.NotFound')

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(2)

        expect(cloud.billable()).toEqual([expect.stringMatching(/^AWS::EC2::Volume /)])
        expect(cloud.schedules.size).toBe(2)
    })

    it('keeps the schedules when EC2 cannot find a host whose volumes the run recorded only in part', async () => {
        const { controller } = prepare({ cloud: { extraHostVolumes: [{ outlives: true }] } })
        let recorded = 0
        cloud.failWhen('put-object', (args) => args.some((arg) => arg.includes('/host-volumes/')) && ++recorded > 1)
        cloud.failWhen('describe-instances', () => recorded > 1, 'InvalidInstanceID.NotFound')

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(2)
        await expect(main(['cleanup', profilePath(), leasedRunId()], controller)).resolves.toBe(2)

        expect(cloud.billable()).toEqual([expect.stringMatching(/^AWS::EC2::Volume /)])
        expect(cloud.schedules.size).toBe(2)
    })

    it('judges a run whose host volume an outside schedule snapshotted, without counting the snapshot as left behind', async () => {
        const { controller } = prepare({ env: api.credentials })
        cloud.hostVolumeSnapshots.push({})

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(0)

        expect(cloud.billable()).toEqual([expect.stringMatching(/^AWS::EC2::Snapshot snap-/)])
        expect(cloud.schedules.size).toBe(0)
        expect(released(leasedRunId())).toBe(1)
        expect(published()).toMatchObject({ status: 'passed', teardown_clean: true, teardown_leftovers: [] })
    })

    it.each([
        ['AWS Backup', { 'aws:backup:source-resource': 'i-0' }],
        ['Data Lifecycle Manager', { 'aws:dlm:lifecycle-policy-id': 'policy-0', 'dlm:managed': 'true' }],
    ])('judges a run whose host %s snapshotted with the run tag, and names the snapshot', async (maker, tags) => {
        const { controller } = prepare({ env: api.credentials })
        cloud.hostInstanceSnapshots.push(tags)

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(0)

        const [snapshot] = cloud.billable()
        expect(snapshot).toMatch(/^AWS::EC2::Snapshot snap-/)
        expect(err.join('\n')).toContain(`- ${snapshot}: made outside the run, by ${maker}`)
        expect(cloud.schedules.size).toBe(0)
        expect(released(leasedRunId())).toBe(1)
        expect(published()).toMatchObject({ status: 'passed', teardown_clean: true, teardown_leftovers: [] })
    })

    it('keeps the schedules while a snapshot with a tag anyone can set stays, and cleanup releases the run once it is gone', async () => {
        const { controller } = prepare({ env: api.credentials })
        cloud.hostInstanceSnapshots.push({ 'aws:backup:source-resource': 'i-0' }, { 'dlm:managed': 'true' })

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(2)

        const runId = leasedRunId()
        const unmarked = cloud.resources.find(({ tags }) => tags?.['dlm:managed'])!
        expect(err.join('\n')).toContain(`- AWS::EC2::Snapshot ${unmarked.id}: still tagged`)
        expect(published()).toMatchObject({
            teardown_clean: false,
            teardown_leftovers: [
                `AWS::EC2::Snapshot ${unmarked.id}: still tagged, with no AWS Backup or Data Lifecycle Manager tag`,
            ],
        })
        expect(cloud.schedules.size).toBe(2)
        expect(lastReceipt(runId)).toMatchObject({ clean: false })

        now = new Date(now.getTime() + 60_000)
        await expect(main(['cleanup', profilePath(), runId], controller)).resolves.toBe(2)
        expect(cloud.schedules.size).toBe(2)
        expect(released(runId)).toBe(0)
        expect(lastReceipt(runId)).toMatchObject({ clean: false })

        cloud.resources.splice(cloud.resources.indexOf(unmarked), 1)
        now = new Date(now.getTime() + 60_000)
        await expect(main(['cleanup', profilePath(), runId], controller)).resolves.toBe(0)

        expect(cloud.schedules.size).toBe(0)
        expect(released(runId)).toBe(1)
        expect(lastReceipt(runId)).toMatchObject({
            clean: true,
            resources: expect.arrayContaining([
                expect.objectContaining({ madeBy: 'AWS Backup', state: 'made outside the run, by AWS Backup' }),
            ]),
        })
    })

    it('changes nothing on a second cleanup of a torn-down run', async () => {
        const { controller } = prepare()
        await main(['run', profilePath(), FAILOVER_CARD], controller)
        const runId = leasedRunId()
        const resources = structuredClone(cloud.resources)

        await expect(main(['cleanup', profilePath(), runId], controller)).resolves.toBe(0)

        expect(cloud.resources).toEqual(resources)
        expect(cloud.stacks.size).toBe(0)
        expect(cloud.schedules.size).toBe(0)
    })

    it('stops a card the dead controller left running before cleanup deletes the stack', async () => {
        const { controller } = prepare()
        let cardStarted!: () => void
        const died = new Promise<void>((resolve) => (cardStarted = resolve))
        onSleep = () => {
            if ([...cloud.objects.keys()].some((key) => key.endsWith('/host/started'))) {
                cardStarted()
                return new Promise(() => undefined)
            }
        }
        void main(['run', profilePath(), FAILOVER_CARD], controller)
        await died
        onSleep = undefined
        const runId = leasedRunId()
        let evidenceAtDelete: boolean | undefined
        cloud.beforeCall('delete-stack', () => {
            evidenceAtDelete ??= cloud.objects.has(`runs/${runId}/evidence/SHA256SUMS`)
        })

        await expect(main(['cleanup', profilePath(), runId], controller)).resolves.toBe(0)

        expect(evidenceAtDelete).toBe(true)
        expect(cloud.billable()).toEqual([])
    })

    it.each<
        [
            string,
            Partial<FakeCloudOptions>,
            (fake: FakeCloud) => void,
            string,
            string,
            { printed?: string; published?: Record<string, unknown> }?,
        ]
    >([
        [
            'an idle reader under the idle limit and a T0 minute above it',
            { readerAcu: IDLE_THEN_PROMOTED },
            () => undefined,
            'passed',
            '',
        ],
        [
            'an average-only minute before T0 at the reader minimum',
            {
                readerAcu: IDLE_THEN_PROMOTED.map((minute) => (minute.minute === -3 ? { minute: -3, avg: 1 } : minute)),
            },
            () => undefined,
            'passed',
            '',
        ],
        [
            'a minute after T0 whose maximum CloudWatch left out',
            {
                readerAcu: [...IDLE_THEN_PROMOTED, { minute: 3, avg: 9 }],
            },
            () => undefined,
            'passed',
            '',
            { published: { acu_after_t0_max: [4, 8, 8, null] } },
        ],
        [
            'minutes after T0 with averages and no maxima',
            {
                readerAcu: [
                    ...IDLE_THEN_PROMOTED.filter(({ minute }) => minute < 0),
                    { minute: 0, avg: 2.4 },
                    { minute: 1, avg: 6 },
                    { minute: 2, avg: 6 },
                ],
            },
            () => undefined,
            'invalid',
            'no measured reader maximum from T0 on',
            {
                published: {
                    acu_t0_minute_max: null,
                    acu_peak: null,
                    acu_seconds_to_peak: null,
                    acu_after_t0_max: [null, null, null],
                },
            },
        ],
        [
            'a complete minute before T0 above the idle limit',
            {
                readerAcu: [
                    ...minutes(-5, -3, 1, 1),
                    ...minutes(-2, -2, 3, 2.6),
                    ...minutes(-1, -1, 1, 1),
                    ...minutes(0, 0, 2.5, 1.4),
                    ...minutes(1, 2, 8, 6),
                ],
            },
            () => undefined,
            'invalid',
            'reader above its 2.5 ACU idle limit before T0 ({-2})',
        ],
        [
            'a minute before T0 above the idle limit whose average CloudWatch left out',
            {
                readerAcu: [
                    ...minutes(-5, -3, 1, 1),
                    { minute: -2, max: 3 },
                    ...minutes(-1, -1, 1, 1),
                    ...minutes(0, 0, 2.5, 1.4),
                    ...minutes(1, 2, 8, 6),
                ],
            },
            () => undefined,
            'invalid',
            'no reader average before T0 to show the reader under its 2.5 ACU idle limit ({-2})',
        ],

        [
            'a minute before T0 under the idle limit whose maximum CloudWatch left out',
            {
                readerAcu: IDLE_THEN_PROMOTED.map((minute) => (minute.minute === -3 ? { minute: -3, avg: 2 } : minute)),
            },
            () => undefined,
            'passed',
            '',
        ],
        [
            'a minute before T0 below the reader minimum whose maximum CloudWatch left out',
            {
                readerAcu: [
                    ...minutes(-5, -3, 1, 1),
                    { minute: -2, avg: 0.5 },
                    ...minutes(-1, -1, 1, 1),
                    ...minutes(0, 0, 2.5, 1.4),
                    ...minutes(1, 2, 8, 6),
                ],
            },
            () => undefined,
            'invalid',
            'reader capacity under its 1 ACU minimum before T0 ({-2})',
        ],
        [
            'a minute before T0 above the idle limit whose maximum CloudWatch left out',
            {
                readerAcu: [
                    ...minutes(-5, -3, 1, 1),
                    { minute: -2, avg: 3 },
                    ...minutes(-1, -1, 1, 1),
                    ...minutes(0, 0, 2.5, 1.4),
                    ...minutes(1, 2, 8, 6),
                ],
            },
            () => undefined,
            'invalid',
            'reader above its 2.5 ACU idle limit before T0 ({-2})',
        ],
        [
            'no capacity for the minute before T0',
            { readerAcu: IDLE_THEN_PROMOTED.filter(({ minute }) => minute !== -1) },
            () => undefined,
            'invalid',
            'no reader maximum for the minute before T0',
        ],
        [
            'a CloudWatch series with fewer values than timestamps',
            { readerAcu: IDLE_THEN_PROMOTED, shortValuesOf: 'Average' },
            () => undefined,
            'invalid',
            'could not read the reader capacity',
        ],
        [
            'a CloudWatch timestamp that is not a time',
            { readerAcu: IDLE_THEN_PROMOTED, unknownTimestampOf: 'Average' },
            () => undefined,
            'invalid',
            'could not read the reader capacity',
        ],
        [
            'the oldest of the five minutes before T0 missing',
            { readerAcu: IDLE_THEN_PROMOTED.filter(({ minute }) => minute !== -5) },
            () => undefined,
            'invalid',
            'no reader capacity in the 5 minutes before T0 for',
        ],
        [
            'a whole minute missing from the five before T0',
            { readerAcu: IDLE_THEN_PROMOTED.filter(({ minute }) => minute !== -2) },
            () => undefined,
            'invalid',
            'no reader capacity in the 5 minutes before T0 for',
        ],
        [
            'a series that ends before T0',
            { readerAcu: minutes(-3, -1, 1, 1) },
            () => undefined,
            'invalid',
            'no measured reader maximum from T0 on',
        ],
        [
            'no capacity before T0',
            { readerAcu: [...minutes(0, 0, 2.5, 1.4), ...minutes(1, 2, 8, 6)] },
            () => undefined,
            'invalid',
            'no reader capacity before T0',
        ],
        [
            'capacity CloudWatch cannot answer',
            { readerAcu: minutes(-3, 2, 1, 1) },
            (fake) => fake.failWhen('get-metric-data', (args) => args.includes('--scan-by')),
            'invalid',
            'could not read the reader capacity',
        ],
        [
            'an average above the idle limit in a minute whose maximum is under it',
            {
                readerAcu: IDLE_THEN_PROMOTED.map((minute) =>
                    minute.minute === -2 ? { ...minute, max: 2, avg: 3 } : minute
                ),
            },
            () => undefined,
            'invalid',
            'reader above its 2.5 ACU idle limit before T0 ({-2})',
        ],
        [
            'a maximum before T0 under the reader minimum',
            {
                readerAcu: IDLE_THEN_PROMOTED.map((minute) =>
                    minute.minute === -3 ? { minute: minute.minute, max: 0 } : minute
                ),
            },
            () => undefined,
            'invalid',
            'reader capacity under its 1 ACU minimum before T0 ({-3})',
        ],
        [
            'an average before T0 under the reader minimum',
            {
                readerAcu: IDLE_THEN_PROMOTED.map((minute) =>
                    minute.minute === -3 ? { ...minute, avg: 0.5 } : minute
                ),
            },
            () => undefined,
            'invalid',
            'reader capacity under its 1 ACU minimum before T0 ({-3})',
        ],
        [
            'an average before T0 above its maximum, both under the idle limit',
            {
                readerAcu: IDLE_THEN_PROMOTED.map((minute) =>
                    minute.minute === -3 ? { ...minute, avg: 1.2 } : minute
                ),
            },
            () => undefined,
            'invalid',
            'reader average above its maximum before T0 ({-3})',
        ],
        [
            'a reader above the idle limit in the oldest of the five minutes before T0',
            {
                readerAcu: [
                    ...minutes(-12, -6, 1, 1),
                    { minute: -5, max: 3, avg: 2.8 },
                    ...minutes(-4, -1, 1, 1),
                    ...minutes(0, 0, 2.5, 1.4),
                    ...minutes(1, 2, 8, 6),
                ],
            },
            () => undefined,
            'invalid',
            'reader above its 2.5 ACU idle limit before T0 ({-5})',
        ],
        [
            'a failover request the runner dates two days before the run',
            {
                card: {
                    intentAt: new Date(T.getTime() - 2 * 24 * HOUR_MS).toISOString(),
                    eventFields: {
                        acu_peak: 9,
                        acu_after_t0_max: [4],
                        acu_pre_t0_above_idle: ['x'],
                        acu_pre_t0_avg: [1],
                        reader_at_t0: 'warm',
                    },
                },
            },
            () => undefined,
            'invalid',
            'falls outside the run',
            {
                printed: 'falls outside the run, so the reader was not judged.',
                published: {
                    acu_peak: null,
                    acu_after_t0_max: null,
                    acu_pre_t0_above_idle: null,
                    acu_pre_t0_avg: null,
                    reader_at_t0: null,
                },
            },
        ],
        [
            'a failover entry without the instant of its request',
            { card: { journalsIntent: false } },
            () => undefined,
            'invalid',
            'the runner recorded no pg.failover request',
        ],
        [
            'CloudWatch refusing the average series',
            { averageStatuses: ['Forbidden'] },
            () => undefined,
            'invalid',
            "CloudWatch's avg series came back Forbidden, not Complete",
        ],
        [
            'a card that passes before its failover',
            { card: { takesMs: HOUR_MS / 6 } },
            () => undefined,
            'invalid',
            'the runner recorded no pg.failover',
        ],
        [
            'a runner status outside passed, failed and invalid',
            { card: { runnerStatus: 'skipped' } },
            () => undefined,
            'invalid',
            'could not read the runner scorecard',
        ],
        [
            'a passed scorecard from a runner that then exited invalid',
            { card: { exitCode: 2, runnerStatus: 'passed' } },
            () => undefined,
            'invalid',
            'the runner exited 2 after it saved a passed scorecard',
        ],
    ])('judges the run on %s and publishes it', async (_, cloudOptions, arrange, status, reason, also = {}) => {
        const { controller } = prepare({ cloud: cloudOptions, env: api.credentials })
        arrange(cloud)

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(status === 'passed' ? 0 : 2)

        expect(published()).toMatchObject({ run_id: leasedRunId(), status })
        const t0Minute = Date.parse(String(published().t0_at)) - (Date.parse(String(published().t0_at)) % 60_000)
        expect(published().status_reason).toContain(
            reason.replace(/\{(-?\d+)\}/g, (_, minute: string) =>
                new Date(t0Minute + Number(minute) * 60_000).toISOString()
            )
        )
        if (also.printed !== undefined) {
            expect(out).toContainEqual(expect.stringContaining(also.printed))
        }
        expect(published()).toMatchObject(also.published ?? {})
        if (status === 'passed') {
            expect(published()).toMatchObject({
                acu_pre_t0_max: 2,
                acu_t0_minute_max: 4,
                acu_peak: 8,
                acu_seconds_to_peak: 60,
                acu_after_t0_max: [4, 8, 8],
                reader_acu_at_t0: 1.5,
                reader_at_t0: 'cold',
                ...also.published,
            })
            const t0 = Date.parse(String(published().t0_at))
            expect(published().acu_gaps).not.toContain(new Date(t0 - (t0 % 60_000)).toISOString())
            expect(out).toContain(`The reader sat at 1.5 ACU in the minute before T0 (${published().t0_at}).`)
        }
    })

    it('passes a reader idle on average in the five minutes before T0, and lists every minute above its idle limit', async () => {
        const { controller } = prepare({
            cloud: {
                readerAcu: [
                    ...minutes(-12, -7, 1, 1),
                    { minute: -6, max: 3, avg: 2.8 },
                    ...minutes(-5, -4, 1, 1),
                    { minute: -3, max: 5, avg: 1.6 },
                    ...minutes(-2, -1, 1, 1),
                    ...minutes(0, 0, 2.5, 1.4),
                    ...minutes(1, 2, 8, 6),
                ],
            },
            env: api.credentials,
        })

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(0)

        const t0Minute = Date.parse(String(published().t0_at)) - (Date.parse(String(published().t0_at)) % 60_000)
        expect(published()).toMatchObject({
            status: 'passed',
            acu_pre_t0_max: 5,
            acu_pre_t0_above_idle: [-6, -3].map((minute) => new Date(t0Minute + minute * 60_000).toISOString()),
        })
    })

    it.each<[string, FakeCloudOptions['readerAcu'], (number | null)[], string, string, string]>([
        [
            'passes on a reader above its idle limit before T0, and marks the reader warm',
            [...minutes(-5, -3, 1, 1), ...minutes(-2, -2, 3, 2.6), ...minutes(-1, -1, 4, 3), ...minutes(0, 2, 8, 6)],
            [1, 1, 1, 2.6, 3],
            'passed',
            '',
            'warm',
        ],
        [
            'still refuses a reader under its minimum before T0',
            [...minutes(-5, -3, 3, 2.6), ...minutes(-2, -2, 3, 0.5), ...minutes(-1, -1, 4, 3), ...minutes(0, 2, 8, 6)],
            [2.6, 2.6, 2.6, 0.5, 3],
            'invalid',
            'reader capacity under its 1 ACU minimum before T0',
            'warm',
        ],
        [
            'marks a reader that was warm earlier but idle in the minute before T0 cold',
            [...minutes(-5, -2, 3, 2.8), ...minutes(-1, -1, 4, 1), ...minutes(0, 2, 8, 6)],
            [2.8, 2.8, 2.8, 2.8, 1],
            'passed',
            '',
            'cold',
        ],
        [
            'marks the reader unknown when the minute before T0 has no average',
            [...minutes(-5, -2, 3, 2.8), { minute: -1, max: 4 }, ...minutes(0, 2, 8, 6)],
            [2.8, 2.8, 2.8, 2.8, null],
            'passed',
            '',
            'unknown',
        ],
        [
            'refuses a reading above the reader maximum before T0',
            [...minutes(-5, -3, 3, 2.8), ...minutes(-2, -2, 40, 3), ...minutes(-1, -1, 4, 3), ...minutes(0, 2, 8, 6)],
            [2.8, 2.8, 2.8, 3, 3],
            'invalid',
            'reader above its 32 ACU maximum before T0',
            'warm',
        ],
        [
            'passes a reading above the reader maximum before the five judged minutes',
            [...minutes(-6, -6, 40, 3), ...minutes(-5, -2, 1, 1), ...minutes(-1, -1, 4, 3), ...minutes(0, 2, 8, 6)],
            [1, 1, 1, 1, 3],
            'passed',
            '',
            'warm',
        ],
        [
            'refuses an average above the reader maximum before T0 with no maximum beside it',
            [...minutes(-5, -3, 3, 2.8), { minute: -2, avg: 33 }, ...minutes(-1, -1, 4, 3), ...minutes(0, 2, 8, 6)],
            [2.8, 2.8, 2.8, 33, 3],
            'invalid',
            'reader above its 32 ACU maximum before T0',
            'warm',
        ],
        [
            'keeps the averages and the label before T0 when no reader maximum follows T0',
            [...minutes(-5, -2, 1, 1), ...minutes(-1, -1, 4, 3)],
            [1, 1, 1, 1, 3],
            'invalid',
            'no measured reader maximum from T0 on',
            'warm',
        ],
    ])('judges a card that fails a warm reader over: %s', async (_, readerAcu, avgs, status, reason, label) => {
        const card = parse(readFileSync(path.join(__dirname, '..', 'cards', `${FAILOVER_CARD}.yaml`), 'utf8'))
        const warm = { ...card, valves: [{ ...card.valves[0], dose: { warmReader: true } }] }
        const { controller } = prepare({
            cloud: { readerAcu },
            env: api.credentials,
            cards: { [FAILOVER_CARD]: stringify(warm) },
        })

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(status === 'passed' ? 0 : 2)

        expect(published()).toMatchObject({ status, reader_at_t0: label, reader_acu_at_t0: 4, acu_pre_t0_avg: avgs })
        expect(published().status_reason).toContain(reason)
        expect(published().status_reason).not.toContain('idle limit')
    })

    const RUNNER_REASON_CARDS: [string, Partial<FakeCloudOptions>, string][] = [
        [
            FAILOVER_CARD,
            {
                readerAcu: IDLE_THEN_PROMOTED.map((minute) =>
                    minute.minute === -3 ? { ...minute, avg: 1.2 } : minute
                ),
            },
            'reader average above its maximum before T0 ({-3})',
        ],
        [
            'cyclotron-scale',
            { liveReaderAcu: { maxima: [1, 1, 1, 1, 1] }, shortValuesOf: 'Average' },
            "could not read the reader capacity: CloudWatch's avg series has 5 timestamps and 4 values",
        ],
    ]
    const RUNNER_REASONS: [string, unknown, string][] = [
        ['a text', 'the drive stopped early', 'the drive stopped early'],
        ['an empty', '', ''],
        ['no', undefined, ''],
        ['a non-text', { toString: null }, ''],
    ]

    it.each(
        RUNNER_REASON_CARDS.flatMap(([card, controllerSetup, controllerReason]) =>
            (['failed', 'invalid'] as const).flatMap((runnerStatus) =>
                [true, false].flatMap((withControllerReason) =>
                    RUNNER_REASONS.filter(([kind]) => withControllerReason || kind !== 'a non-text').map(
                        ([kind, runnerStatusReason, text]) =>
                            [
                                card,
                                runnerStatus,
                                withControllerReason ? 'with' : 'without',
                                kind,
                                withControllerReason ? controllerSetup : {},
                                runnerStatusReason,
                                withControllerReason ? 'invalid' : runnerStatus,
                                withControllerReason
                                    ? [
                                          controllerReason,
                                          ...(text ? [`the runner saved a ${runnerStatus} scorecard: ${text}`] : []),
                                      ].join('; ')
                                    : text,
                            ] as const
                    )
                )
            )
        )
    )(
        'publishes the status reason of %s for a runner verdict of %s, %s a controller reason, and %s runner reason',
        async (card, runnerStatus, _controller, _kind, controllerSetup, runnerStatusReason, status, reason) => {
            const { controller } = prepare({
                cloud: {
                    ...controllerSetup,
                    card: { exitCode: runnerStatus === 'failed' ? 1 : 2, runnerStatus, runnerStatusReason },
                },
                env: api.credentials,
            })

            await expect(main(['run', profilePath(), card], controller)).resolves.toBe(status === 'failed' ? 1 : 2)

            const t0Minute = Date.parse(String(published().t0_at)) - (Date.parse(String(published().t0_at)) % 60_000)
            expect(published()).toMatchObject({ run_id: leasedRunId(), card_id: card, status })
            expect(published().status_reason).toBe(
                reason.replace(/\{(-?\d+)\}/g, (_, minute: string) =>
                    new Date(t0Minute + Number(minute) * 60_000).toISOString()
                )
            )
        }
    )

    it.each<[string, number, number, string, string]>([
        [
            'under the highest reader maximum before T0',
            1.5,
            2,
            'invalid',
            'reader above its 1.5 ACU idle limit before T0',
        ],
        ['at the highest reader maximum before T0', 2, 0, 'passed', ''],
    ])(
        'judges the reader against an idle limit its own profile sets %s',
        async (_, idleMax, exitCode, status, reason) => {
            const { controller } = prepare({
                profile: (p) => ({ ...p, readerAcu: { ...p.readerAcu, idleMax } }),
                cloud: { readerAcu: IDLE_THEN_PROMOTED },
                env: api.credentials,
            })

            await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(exitCode)

            expect(published()).toMatchObject({ status, reader_acu_at_t0: 1.5 })
            expect(published().status_reason).toContain(reason)
        }
    )

    it.each<[string, Partial<FakeCloudOptions>, string, string]>([
        [
            'CloudWatch refuses only the average series',
            { readerAcu: IDLE_THEN_PROMOTED, averageStatuses: ['Forbidden'] },
            'Could not read the reader capacity, so its ACU in the minute before T0',
            'could not read the reader capacity',
        ],
        [
            'CloudWatch has an average at the reader minimum but no maximum for the minute before T0',
            {
                readerAcu: IDLE_THEN_PROMOTED.map((minute) => (minute.minute === -1 ? { minute: -1, avg: 1 } : minute)),
            },
            'CloudWatch has no reader maximum for the minute before T0',
            'no reader maximum for the minute before T0',
        ],
    ])('names what is missing when %s', async (_, cloudOptions, summary, reason) => {
        const { controller } = prepare({ cloud: cloudOptions, env: api.credentials })

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(2)

        expect(out.join('\n')).toContain(summary)
        expect(published()).toMatchObject({ status: 'invalid', reader_acu_at_t0: null })
        expect(published().status_reason).toContain(reason)
    })

    it('publishes the receipt, the cost estimate and the fingerprint beside the runner measurements', async () => {
        const readerAcu: ReaderMinute[] = [
            ...minutes(-30, -1, 1, 1),
            ...minutes(0, 9, 6, 5),
            ...minutes(12, 29, 6, 5),
            { minute: 30, max: 6 },
        ]
        const { controller } = prepare({ cloud: { readerAcu }, env: api.credentials })

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(0)

        const runId = leasedRunId()
        const { createdAt } = parseJSON(cloud.objects.get(`runs/${runId}/manifest.json`)!) as { createdAt: string }
        const properties = published()
        const hours = (Date.parse(String(properties.ended_at)) - Date.parse(createdAt)) / HOUR_MS
        const t0 = Date.parse(String(properties.t0_at))
        const minuteAt = (offset: number): string => new Date(t0 - (t0 % 60_000) + offset * 60_000).toISOString()
        const cardEndOffset = Math.floor((cardOf(runId).endedAt - (t0 - (t0 % 60_000))) / 60_000)
        const gapOffsets = [10, 11, ...Array.from({ length: cardEndOffset - 29 }, (_, i) => 30 + i)]
        expect(properties).toMatchObject({
            run_id: runId,
            origin: 'cloud-manual',
            target: 'cloud',
            started_at: createdAt,
            status: 'passed',
            m_writer_recovery_s: 42,
            environment_kind: 'run-host',
            writer_class: 'db.r8g.2xlarge',
            reader_acu_min: 1,
            reader_acu_max: 32,
            reader_acu_idle_max: 2.5,
            reader_monitoring_interval_seconds: 60,
            host_class: 'm7i.8xlarge',
            engine_version: '16.4',
            pooler_replicas: 2,
            cloud_profile_hash: sha256(readFileSync(profilePath(), 'utf8')),
            runner_profile_hash: sha256(readFileSync(path.join(dir, 'runner.yaml'), 'utf8')),
            teardown_clean: true,
            teardown_leftovers: [],
            acu_gaps: gapOffsets.map(minuteAt),
            cost_estimate_excluded: ['data transfer', 'S3 requests', 'Enhanced Monitoring log ingestion'],
        })
        expect(properties.deviations).toEqual(expect.arrayContaining([expect.stringMatching(/team skew/)]))
        expect(properties.cost_estimate_items).toEqual(
            expect.arrayContaining([
                `writer db.r8g.2xlarge, ${hours.toFixed(2)} h: $${hours.toFixed(2)}`,
                `reader, 2.83 ACU-hours, ${gapOffsets.length} minutes missing: $0.28`,
            ])
        )
        const items = properties.cost_estimate_items as string[]
        const total = items.reduce((sum, item) => sum + Number(/\$(\d+\.\d\d)$/.exec(item)![1]), 0)
        expect(properties.cost_estimate_usd).toBeCloseTo(total, 1)
        expect(parseJSON(cloud.objects.get(`runs/${runId}/scorecard.json`)!)).toEqual(properties)
    })

    it('counts every minute of the card as missing when CloudWatch returns no reader capacity', async () => {
        const { controller } = prepare({ cloud: { readerAcu: [] }, env: api.credentials })

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(2)

        const { startedAt, endedAt } = cardOf(leasedRunId())
        const minuteIso = (at: number): string => new Date(at - (at % 60_000)).toISOString()
        const gaps = published().acu_gaps as string[]
        const cardMinutes = (Date.parse(minuteIso(endedAt)) - Date.parse(minuteIso(startedAt))) / 60_000 + 1
        expect(gaps).toEqual(
            Array.from({ length: cardMinutes }, (_, i) =>
                new Date(Date.parse(minuteIso(startedAt)) + i * 60_000).toISOString()
            )
        )
        expect(published().cost_estimate_items).toContainEqual(
            expect.stringContaining(`reader, 0.00 ACU-hours, ${gaps.length} minutes missing`)
        )
    })

    it('fingerprints runs alike only when their environment matches', async () => {
        const fingerprintOf = async (profile: Setup['profile']): Promise<unknown> => {
            api.captured.length = 0
            const { controller } = prepare({ profile, env: api.credentials })
            await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(0)
            return published().fingerprint
        }

        const first = await fingerprintOf((p) => p)
        const repriced = await fingerprintOf((p) => ({
            ...p,
            admission: { ...p.admission, rates: { ...p.admission.rates, hostPerHour: 2 } },
        }))
        const other = await fingerprintOf((p) => ({
            ...p,
            pooler: { ...p.pooler, settings: { ...p.pooler.settings, default_pool_size: 40 } },
        }))
        const monitoredEverySecond = await fingerprintOf((p) => ({ ...p, readerMonitoringIntervalSeconds: 1 }))
        const monitoredEveryFiveSeconds = await fingerprintOf((p) => ({ ...p, readerMonitoringIntervalSeconds: 5 }))
        const monitoredEveryFiveSecondsAgain = await fingerprintOf((p) => ({
            ...p,
            readerMonitoringIntervalSeconds: 5,
        }))
        const lowerIdleLimit = await fingerprintOf((p) => ({ ...p, readerAcu: { ...p.readerAcu, idleMax: 2 } }))

        expect(first).toMatch(/^[0-9a-f]{64}$/)
        expect(repriced).toBe(first)
        expect(other).not.toBe(first)
        expect(monitoredEverySecond).not.toBe(first)
        expect(monitoredEveryFiveSeconds).not.toBe(monitoredEverySecond)
        expect(monitoredEveryFiveSecondsAgain).toBe(monitoredEveryFiveSeconds)
        expect(lowerIdleLimit).not.toBe(first)
    })

    it.each<[string, Setup['profile']]>([
        ['without an idle limit', ({ readerAcu: { idleMax: _, ...readerAcu }, ...p }) => ({ ...p, readerAcu })],
        ['with an idle limit', (p) => p],
    ])('keeps the fingerprint of a scale run under a profile %s', async (_, profile) => {
        const { controller } = prepare({ profile, env: api.credentials })

        await main(['run', profilePath(), 'cyclotron-scale'], controller)

        expect(published().fingerprint).toBe('2065d69326248cfa85df8346e4b82628228fe78b97b2e9fcacf8edfdcc65aa94')
    })

    it.each<[string, (fake: FakeCloud) => void, (volumeId: string) => unknown]>([
        ['its receipt lists', () => undefined, (volumeId) => [expect.stringContaining(volumeId)]],
        [
            'an unreadable receipt reports as unknown',
            (fake) => fake.failWhen('get-object', (args) => args.some((arg) => arg.includes('/receipts/'))),
            () => [expect.stringMatching(/^unknown: the teardown receipt could not be read/)],
        ],
        [
            'a receipt teardown could not save reports as unknown',
            (fake) => fake.failWhen('put-object', (args) => args.some((arg) => arg.includes('/receipts/'))),
            () => [expect.stringMatching(/^unknown: teardown saved no receipt/)],
        ],
        [
            'a listing teardown could not finish reports as unknown',
            (fake) => fake.failOnCall('get-resources', 1),
            () => expect.arrayContaining([expect.stringMatching(/^unknown: could not list /)]),
        ],
    ])('publishes an invalid run with what teardown left behind, which %s', async (_, arrange, leftovers) => {
        const { controller } = prepare({ cloud: { outlives: ['AWS::EC2::Volume'] }, env: api.credentials })
        arrange(cloud)

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(2)

        const [volume] = cloud.billable()
        expect(published()).toMatchObject({ status: 'invalid', teardown_clean: false })
        expect(published().teardown_leftovers).toEqual(leftovers(volume.split(' ')[1]))
    })

    it('exits as a failed scorecard write when Scenario runs refuses an invalid scorecard', async () => {
        const { controller } = prepare({
            cloud: { outlives: ['AWS::EC2::Volume'] },
            env: { ...api.credentials, SCENARIO_RUNS_PROJECT_TOKEN: 'wrong' },
        })

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(3)

        expect(api.captured).toEqual([])
    })

    it.each<[string, NodeJS.ProcessEnv, RegExp]>([
        ['missing', {}, /Scenario runs credentials are not set/],
        ['partial', { SCENARIO_RUNS_PROJECT_ID: '1' }, /Missing: .*SCENARIO_RUNS_READ_KEY/],
    ])('refuses a direct run before admission when Scenario runs credentials are %s', async (_story, env, reason) => {
        const { controller } = prepare({ env })

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(3)

        expect(out.join('\n')).not.toMatch(/Admitted estimate|Leased run/)
        expect(cloud.objects.size).toBe(0)
        expect(cloud.resources).toEqual([])
        expect(err.join('\n')).toMatch(reason)
        expect(api.captured).toEqual([])
    })

    it('exits with a write failure when the scorecard cannot be saved for the workflow', async () => {
        const { controller } = prepare({ env: { ...api.credentials, SCENARIO_PUBLISH_IN_WORKFLOW: '1' } })
        cloud.failWhen('put-object', (args) => args.some((arg) => /^runs\/[^/]+\/scorecard\.json$/.test(arg)))

        await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(3)

        expect(err.join('\n')).toContain('Could not keep the scorecard')
        expect(api.captured).toEqual([])
    })

    describe('reporting to the run store', () => {
        let store: TestStore

        beforeAll(async () => {
            store = await startTestStore('cloud')
        })

        afterAll(() => store.close())

        it('keeps the verdict and saves the scorecard for a workflow that publishes separately', async () => {
            const { controller } = prepare({
                env: { ...api.credentials, ...store.envOf(dir), SCENARIO_PUBLISH_IN_WORKFLOW: '1' },
            })

            await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(0)

            const runId = leasedRunId()
            expect(parseJSON(cloud.objects.get(`runs/${runId}/scorecard.json`)!)).toMatchObject({ status: 'passed' })
            expect(api.captured).toEqual([])
            expect(await store.read(runId)).toBeUndefined()
        })

        it.each<[string, NodeJS.ProcessEnv]>([
            ['a new run id', {}],
            ['the run id its caller gives', { SCENARIO_RUN_ID: GIVEN_RUN_ID }],
        ])('stores the scorecard it publishes as a Workflows run under %s', async (_story, env) => {
            const { controller } = prepare({ env: { ...env, ...api.credentials, ...store.envOf(dir) } })

            await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(0)

            const runId = env.SCENARIO_RUN_ID ?? leasedRunId()
            expect(published()).toMatchObject({ run_id: runId })
            expect(await store.read(runId)).toMatchObject({
                scorecard: published(),
                adapters: ['workflows'],
                owners: [],
                target: 'cloud',
            })
            expect(out).toContain('Reported the run to the run store.')
        })

        it.each<[string, (home: string) => NodeJS.ProcessEnv, RegExp]>([
            ['the run store is down', (home) => storeEnvOf(home, UNREACHABLE_STORE), /the run store did not answer/],
            [
                'the run token cannot be read',
                (home) => {
                    const env = storeEnvOf(home, UNREACHABLE_STORE)
                    const tokenPath = storeTokenPathOf(env)
                    rmSync(tokenPath)
                    mkdirSync(tokenPath)
                    return env
                },
                /the run token could not be read: EISDIR/,
            ],
        ])('keeps its exit code and warns when %s', async (_story, envOf, said) => {
            const { controller } = prepare({ env: { ...api.credentials, ...envOf(dir) } })

            await expect(main(['run', profilePath(), FAILOVER_CARD], controller)).resolves.toBe(0)

            expect(err.join('\n')).toMatch(new RegExp(`Could not report the run to the run store: ${said.source}`))
        })
    })

    it('deletes the stack by schedule when the controller dies after creating it', async () => {
        const { controller } = prepare({ cloud: { host: 'silent' } })
        let waitingForHost!: () => void
        const died = new Promise<void>((resolve) => (waitingForHost = resolve))
        onSleep = () => {
            waitingForHost()
            return new Promise(() => undefined)
        }
        void main(['run', profilePath(), FAILOVER_CARD], controller)
        await died
        const runId = leasedRunId()
        expect(cloud.billable()).not.toEqual([])

        now = new Date(T.getTime() + 6 * HOUR_MS + 60_000)
        cloud.tick()

        expect(cloud.deleteStackRequests).toEqual([{ stackName: `scn-${runId}`, at: '2026-03-02T16:00:00.000Z' }])
        expect(cloud.billable()).toEqual([])
    })
})
