import '~/tests/helpers/mocks/date.mock'

import { FixtureHogFlowBuilder } from '~/cdp/_tests/builders/hogflow.builder'
import { HogFlow } from '~/cdp/schema/hogflow'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { PostgresUse } from '~/common/utils/db/postgres'
import { waitForExpect } from '~/tests/helpers/expectations'
import { forSnapshot } from '~/tests/helpers/snapshots'
import { createTeam, createTestTeamFixture } from '~/tests/helpers/sql'
import { INVALID_TEAM_ID_KEYS } from '~/tests/helpers/team'
import { Hub } from '~/types'

import { QuotaLimiting } from '../../../common/services/quota-limiting.service'
import { createExampleInvocation } from '../../_tests/fixtures'
import { hideHogFlowsFromReplica, insertHogFlow } from '../../_tests/fixtures-hogflows'
import { RecipientsManagerService } from '../managers/recipients-manager.service'
import { getEmailQueuePriorityClass } from '../messaging/email-priority'
import { EmailSuppressionService, emailSuppressionConfigFromEnv } from '../messaging/email-suppression.service'
import { RecipientPreferencesService } from '../messaging/recipient-preferences.service'
import { LEGACY_TRANSACTIONAL_EMAIL_CUTOFF } from './email-send-class'
import { HogFlowManagerService } from './hogflow-manager.service'
import { checkHogFlowQuotaLimits } from './hogflow-quota-limiting'

describe('HogFlowManager', () => {
    jest.setTimeout(2000)
    let hub: Hub
    let manager: HogFlowManagerService

    let hogFlows: HogFlow[]

    let teamId1: number
    let teamId2: number

    beforeEach(async () => {
        hub = await createHub()
        manager = new HogFlowManagerService(hub.postgres, hub.pubSub, hub.encryptedFields)

        const { organizationId, team } = await createTestTeamFixture(hub.postgres)
        teamId1 = team.id
        teamId2 = await createTeam(hub.postgres, organizationId)

        hogFlows = []

        hogFlows.push(
            await insertHogFlow(
                hub.postgres,
                new FixtureHogFlowBuilder()
                    .withName('Test Hog Flow team 1')
                    .withTeamId(teamId1)
                    .withStatus('active')
                    .build()
            )
        )

        hogFlows.push(
            await insertHogFlow(
                hub.postgres,
                new FixtureHogFlowBuilder()
                    .withName('Test Hog Flow team 1 - other')
                    .withTeamId(teamId1)
                    .withStatus('active')
                    .build()
            )
        )

        hogFlows.push(
            await insertHogFlow(
                hub.postgres,
                new FixtureHogFlowBuilder()
                    .withName('Test Hog Flow team 2')
                    .withTeamId(teamId2)
                    .withStatus('active')
                    .build()
            )
        )
    })

    afterEach(async () => {
        await closeHub(hub)
    })

    function recordRowsFromPostgres(): Record<string, unknown>[] {
        const rows: Record<string, unknown>[] = []
        const query = hub.postgres.query.bind(hub.postgres)
        jest.spyOn(hub.postgres, 'query').mockImplementation(async (...args) => {
            const result = await query(...args)
            rows.push(...result.rows)
            return result
        })
        return rows
    }

    const flowRows = (rows: Record<string, unknown>[], id: string): Record<string, unknown>[] =>
        rows.filter((row) => row.id === id && 'actions' in row)

    const hasPayload = (row: Record<string, unknown>): boolean =>
        Object.entries(row).some(
            ([column, value]) => !['id', 'row_version', 'unchanged'].includes(column) && value !== null
        )

    // Polls on performance.now(), because these tests freeze Date.now()
    async function until(condition: () => boolean | Promise<boolean>): Promise<void> {
        const deadline = performance.now() + 5_000
        while (!(await condition())) {
            if (performance.now() > deadline) {
                throw new Error('Condition not met in time')
            }
            await new Promise((resolve) => setTimeout(resolve, 10))
        }
    }

    async function publishReload(teamId: number, hogFlowIds: string[]): Promise<void> {
        const heard = new Promise<void>((resolve) =>
            hub.pubSub.on<{ teamId: number; hogFlowIds: string[] }>('reload-hog-flows', (message) => {
                if (message.teamId === teamId && hogFlowIds.every((id) => message.hogFlowIds.includes(id))) {
                    resolve()
                }
            })
        )
        await hub.pubSub.publish('reload-hog-flows', JSON.stringify({ teamId, hogFlowIds }))
        await heard
    }

    it('returns the hog flow', async () => {
        let items = await manager.getHogFlowsForTeam(teamId1)
        expect(items.map((item) => item.team_id)).toEqual([teamId1, teamId1])

        expect(
            // The manager's queries are unordered, so sort before snapshotting.
            forSnapshot(
                structuredClone(items).sort((a, b) => a.name.localeCompare(b.name)),
                {
                    overrides: {
                        team_id: 'TEAM_ID',
                        created_at: 'CREATED_AT',
                        updated_at: 'UPDATED_AT',
                    },
                }
            )
        ).toMatchSnapshot()

        await hub.postgres.query(
            PostgresUse.COMMON_WRITE,
            `UPDATE posthog_hogflow SET name='Test Hog Flow team 1 updated', updated_at = NOW() WHERE id = $1`,
            [hogFlows[0].id],
            'testKey'
        )

        const rows = recordRowsFromPostgres()

        await publishReload(teamId1, [hogFlows[0].id, hogFlows[1].id])

        items = await manager.getHogFlowsForTeam(teamId1)

        expect(items.find((item) => item.id === hogFlows[0].id)).toMatchObject({
            id: hogFlows[0].id,
            name: 'Test Hog Flow team 1 updated',
        })
        expect(flowRows(rows, hogFlows[1].id).map(hasPayload)).toEqual([true])
    })

    describe('cache staleness bounds', () => {
        // Own timeout: the polling window below plus DB round-trips can exceed the suite's 2s default
        it('picks up an edit without a reload notification once the background refresh age passes', async () => {
            const baseNow = Date.now()
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                `UPDATE posthog_hogflow SET action_redirects = '{"removed-action": "exit"}', encrypted_inputs = $2 WHERE id = $1`,
                [hogFlows[1].id, hub.encryptedFields.encrypt(JSON.stringify({}))],
                'testKey'
            )
            try {
                let items = await manager.getHogFlowsForTeam(teamId1)
                expect(items.find((item) => item.id === hogFlows[0].id)?.name).toBe('Test Hog Flow team 1')
                const rows = recordRowsFromPostgres()

                // Edit WITHOUT dispatching the reload notification - the missed-publish case
                await hub.postgres.query(
                    PostgresUse.COMMON_WRITE,
                    `UPDATE posthog_hogflow SET name='Renamed without notification' WHERE id = $1`,
                    [hogFlows[0].id],
                    'testKey'
                )

                // Still within the background refresh age: served from cache
                items = await manager.getHogFlowsForTeam(teamId1)
                expect(items.find((item) => item.id === hogFlows[0].id)?.name).toBe('Test Hog Flow team 1')

                // Past the background age (30s + up to 24s jitter) but under the 2 min hard cap:
                // this get serves stale and kicks off a non-blocking refresh
                jest.spyOn(Date, 'now').mockReturnValue(baseNow + 60_000)
                items = await manager.getHogFlowsForTeam(teamId1)
                expect(items.find((item) => item.id === hogFlows[0].id)?.name).toBe('Test Hog Flow team 1')

                // The background refresh lands and the edit becomes visible - self-healed with no
                // markForRefresh. Guards against reverting to the LazyLoader defaults (5 min
                // blocking-only refresh), which would leave this stale until well past 60s.
                await until(
                    async () =>
                        (await manager.getHogFlowsForTeam(teamId1)).find((item) => item.id === hogFlows[0].id)?.name ===
                        'Renamed without notification'
                )

                await until(() => flowRows(rows, hogFlows[1].id).length > 0)
                expect((await manager.getHogFlowsForTeam(teamId1)).map((item) => item.name).sort()).toEqual([
                    'Renamed without notification',
                    'Test Hog Flow team 1 - other',
                ])
                expect(flowRows(rows, hogFlows[0].id).map(hasPayload)).toEqual([true])
                expect(flowRows(rows, hogFlows[1].id).map(hasPayload)).toEqual([false])
            } finally {
                jest.spyOn(Date, 'now').mockReturnValue(baseNow)
            }
        }, 10000)

        it('reads a hot flow in full again once its last full read is ten minutes old', async () => {
            const baseNow = Date.now()
            const id = hogFlows[0].id
            try {
                const rows = recordRowsFromPostgres()
                await manager.getHogFlows([id])
                // A 55 s step passes the background refresh age with its jitter and stays under the hard cap
                for (let step = 1; step <= 11; step++) {
                    jest.spyOn(Date, 'now').mockReturnValue(baseNow + step * 55_000)
                    const answered = flowRows(rows, id).length
                    await manager.getHogFlows([id])
                    await until(() => flowRows(rows, id).length > answered)
                }
                expect(flowRows(rows, id).map(hasPayload)).toEqual([true, ...Array(10).fill(false), true])
            } finally {
                jest.spyOn(Date, 'now').mockReturnValue(baseNow)
            }
        }, 10000)
    })

    it('reads the primary once per batch of workflows the database no longer has, and again once the miss expires', async () => {
        const [deletedId, secondDeletedId, thirdDeletedId] = Array.from(
            { length: 3 },
            () => new FixtureHogFlowBuilder().withTeamId(teamId1).build().id
        )
        const querySpy = jest.spyOn(hub.postgres, 'query')
        const primaryReads = (): number =>
            querySpy.mock.calls.filter(([use, , , tag]) => use === PostgresUse.COMMON_WRITE && tag === 'fetchHogFlows')
                .length
        const baseNow = Date.now()

        try {
            const flows = await Promise.all(
                Array.from({ length: 5 }, () => manager.getHogFlowCheckingPrimaryOnMiss(deletedId))
            )
            expect(flows).toEqual(Array(5).fill(null))
            expect(primaryReads()).toBe(1)

            jest.spyOn(Date, 'now').mockReturnValue(baseNow + 59_000)
            expect(await manager.getHogFlowCheckingPrimaryOnMiss(deletedId)).toBeNull()
            expect(primaryReads()).toBe(1)

            jest.spyOn(Date, 'now').mockReturnValue(baseNow + 61_000)
            expect(await manager.getHogFlowCheckingPrimaryOnMiss(deletedId)).toBeNull()
            expect(primaryReads()).toBe(2)

            const batch = await manager.getHogFlowsCheckingPrimaryOnMiss([
                secondDeletedId,
                thirdDeletedId,
                secondDeletedId,
                hogFlows[0].id,
            ])
            expect(batch).toEqual({
                [secondDeletedId]: null,
                [thirdDeletedId]: null,
                [hogFlows[0].id]: expect.objectContaining({ id: hogFlows[0].id }),
            })
            expect(primaryReads()).toBe(3)
        } finally {
            jest.spyOn(Date, 'now').mockReturnValue(baseNow)
        }
    })

    it('serves a workflow only the primary has from cache until a reload names it or the entry expires', async () => {
        const lateFlow = await insertHogFlow(
            hub.postgres,
            new FixtureHogFlowBuilder().withTeamId(teamId1).withStatus('active').build()
        )
        const querySpy = hideHogFlowsFromReplica(hub.postgres, [lateFlow.id])
        const reads = (): number[] =>
            [PostgresUse.COMMON_READ, PostgresUse.COMMON_WRITE].map(
                (use) =>
                    querySpy.mock.calls.filter(([target, , , tag]) => target === use && tag === 'fetchHogFlows').length
            )
        const lateFlowMatch = expect.objectContaining({ id: lateFlow.id })
        const baseNow = Date.now()

        try {
            expect(await manager.getHogFlowCheckingPrimaryOnMiss(lateFlow.id)).toEqual(lateFlowMatch)
            expect(reads()).toEqual([1, 1])

            jest.spyOn(Date, 'now').mockReturnValue(baseNow + 59_000)
            expect(await manager.getHogFlowsCheckingPrimaryOnMiss([lateFlow.id])).toEqual({
                [lateFlow.id]: lateFlowMatch,
            })
            expect(reads()).toEqual([1, 1])

            manager['onHogFlowsReloaded'](teamId1, [lateFlow.id])
            expect(await manager.getHogFlowCheckingPrimaryOnMiss(lateFlow.id)).toEqual(lateFlowMatch)
            expect(reads()).toEqual([2, 2])

            jest.spyOn(Date, 'now').mockReturnValue(baseNow + 120_000)
            expect(await manager.getHogFlowCheckingPrimaryOnMiss(lateFlow.id)).toEqual(lateFlowMatch)
            expect(reads()).toEqual([3, 3])
        } finally {
            jest.spyOn(Date, 'now').mockReturnValue(baseNow)
        }
    })

    it('keeps no primary result from a read that a reload overtook', async () => {
        const lateFlow = await insertHogFlow(
            hub.postgres,
            new FixtureHogFlowBuilder().withTeamId(teamId1).withStatus('active').build()
        )
        const querySpy = hideHogFlowsFromReplica(hub.postgres, [lateFlow.id])
        const hideFromReplica = querySpy.getMockImplementation()!
        let primaryReadStarted: () => void = () => {}
        const primaryReadInFlight = new Promise<void>((resolve) => {
            primaryReadStarted = resolve
        })
        let releasePrimaryRead: () => void = () => {}
        const primaryReadReleased = new Promise<void>((resolve) => {
            releasePrimaryRead = resolve
        })
        let holdNextPrimaryRead = true
        querySpy.mockImplementation(async (target, queryString, values, tag, logLevel) => {
            const result = await hideFromReplica(target, queryString, values, tag, logLevel)
            if (holdNextPrimaryRead && target === PostgresUse.COMMON_WRITE && tag === 'fetchHogFlows') {
                holdNextPrimaryRead = false
                primaryReadStarted()
                await primaryReadReleased
            }
            return result
        })

        try {
            const overtakenLookup = manager.getHogFlowCheckingPrimaryOnMiss(lateFlow.id)
            await primaryReadInFlight
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                `UPDATE posthog_hogflow SET status = 'draft' WHERE id = $1`,
                [lateFlow.id],
                'testKey'
            )
            manager['onHogFlowsReloaded'](teamId1, [lateFlow.id])
            releasePrimaryRead()
            await overtakenLookup

            expect(await manager.getHogFlowCheckingPrimaryOnMiss(lateFlow.id)).toMatchObject({
                id: lateFlow.id,
                status: 'draft',
            })
        } finally {
            querySpy.mockRestore()
        }
    })

    describe('email sending pause', () => {
        // The pause only reaches the send choke point through the manager's column list, so a
        // column left out of HOG_FLOW_FIELDS silently lets a paused workflow keep sending.
        it('carries the pause state and reaches the worker on a reload', async () => {
            let items = await manager.getHogFlowsForTeam(teamId1)
            expect(items.find((item) => item.id === hogFlows[0].id)?.email_sending_paused_at).toBeNull()

            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                `UPDATE posthog_hogflow
                 SET email_sending_paused_at = NOW(),
                     email_sending_paused_reason = 'Spam complaints reached 2% of the 400 emails sent.',
                     updated_at = NOW()
                 WHERE id = $1`,
                [hogFlows[0].id],
                'testKey'
            )
            // Normally dispatched by the HogFlow post_save signal
            manager['onHogFlowsReloaded'](teamId1, [hogFlows[0].id])

            items = await manager.getHogFlowsForTeam(teamId1)
            const paused = items.find((item) => item.id === hogFlows[0].id)
            expect(paused?.email_sending_paused_at).toBeTruthy()
            expect(paused?.email_sending_paused_reason).toBe('Spam complaints reached 2% of the 400 emails sent.')
        })
    })

    describe('email send class', () => {
        const CATEGORY_ID = '123e4567-e89b-12d3-a456-426614174000'
        const RECIPIENT = 'person@example.com'
        const DAY_MS = 24 * 60 * 60 * 1000

        const insertEventFlowClaimingTransactional = (createdAt: number): Promise<HogFlow> =>
            insertHogFlow(
                hub.postgres,
                new FixtureHogFlowBuilder()
                    .withTeamId(teamId1)
                    .withCreatedAt(new Date(createdAt).toISOString())
                    .withWorkflow({
                        actions: {
                            trigger: { type: 'trigger', config: { type: 'event', filters: {} } },
                            email: {
                                type: 'function_email',
                                config: {
                                    template_id: 'template-email',
                                    message_category_id: CATEGORY_ID,
                                    message_category_type: 'transactional',
                                    inputs: { email: { value: { to: { email: RECIPIENT } } } },
                                },
                            },
                        },
                        edges: [{ from: 'trigger', to: 'email', type: 'continue' }],
                    })
                    .build()
            )

        // The class reads created_at and origin_product, so a column left out of HOG_FLOW_FIELDS
        // either strips every legacy exemption or keeps a client-set one.
        it.each([
            ['after', LEGACY_TRANSACTIONAL_EMAIL_CUTOFF.getTime() + DAY_MS, true, 'bulk', 'opted_out'],
            ['before', LEGACY_TRANSACTIONAL_EMAIL_CUTOFF.getTime() - DAY_MS, false, 'fast', null],
        ])(
            'sends a loaded event flow created %s the cutoff that claims transactional email with quota limited %s, on the %s lane, skipped as %s',
            async (_when, createdAt, quotaLimited, lane, skipped) => {
                const { id } = await insertEventFlowClaimingTransactional(createdAt)
                const flow = (await manager.getHogFlow(id))!
                const email = flow.actions.find((action) => action.id === 'email')!
                const overQuota = { isTeamQuotaLimited: () => Promise.resolve(true) } as unknown as QuotaLimiting
                const recipientPreferences = new RecipientPreferencesService(
                    new RecipientsManagerService(hub.postgres),
                    new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv())
                )
                const invocation = createExampleInvocation(
                    { team_id: teamId1 },
                    {
                        inputs: { email: { to: { email: RECIPIENT } } },
                    }
                )

                expect({
                    quotaLimited: (await checkHogFlowQuotaLimits(flow, teamId1, overQuota)).isLimited,
                    lane: getEmailQueuePriorityClass(email.type === 'function_email' ? email.config : undefined),
                    skipped: await recipientPreferences.shouldSkipAction(invocation, email, [
                        { identifier: RECIPIENT, categoryId: CATEGORY_ID },
                    ]),
                }).toEqual({ quotaLimited, lane, skipped })
            }
        )
    })

    describe('getHogFlowIdsForTeam', () => {
        it('returns function IDs', async () => {
            const result = await manager.getHogFlowIdsForTeams([teamId1, teamId2])

            expect(result[teamId1]).toHaveLength(2)
            expect(result[teamId1]).toContain(hogFlows[0].id)
            expect(result[teamId1]).toContain(hogFlows[1].id)

            expect(result[teamId2]).toHaveLength(1)
            expect(result[teamId2]).toContain(hogFlows[2].id)
        })

        it('loads only the flows whose trigger type the caller asks for', async () => {
            const internalEventFlow = await insertHogFlow(
                hub.postgres,
                new FixtureHogFlowBuilder()
                    .withTeamId(teamId1)
                    .withStatus('active')
                    .withSimpleWorkflow({
                        trigger: {
                            type: 'internal-event',
                            filters: { source: 'internal-events', events: [{ id: '$error_tracking_issue_created' }] },
                        },
                    })
                    .build()
            )

            const ids = await manager.getHogFlowIdsForTeams([teamId1, teamId2], ['internal-event'])
            expect(ids).toEqual({ [teamId1]: [internalEventFlow.id], [teamId2]: [] })

            const flows = await manager.getHogFlowsForTeam(teamId1, ['internal-event'])
            expect(flows.map((flow) => flow.id)).toEqual([internalEventFlow.id])

            expect(await manager.getHogFlowIdsForTeams([teamId1])).toEqual({
                [teamId1]: expect.arrayContaining([hogFlows[0].id, hogFlows[1].id, internalEventFlow.id]),
            })
        })

        it('lists only the flows with a wait step or a conversion goal, and follows edits on reload', async () => {
            const waitStep = {
                type: 'wait_until_condition' as const,
                config: { condition: { filters: null }, max_wait_duration: '5m' },
            }
            const withWait = await insertHogFlow(
                hub.postgres,
                new FixtureHogFlowBuilder()
                    .withTeamId(teamId1)
                    .withWorkflow({
                        actions: { trigger: { type: 'trigger', config: { type: 'batch' } }, wait: waitStep },
                        edges: [],
                    } as any)
                    .build()
            )
            const insertWithConversion = async (conversion: object): Promise<HogFlow> =>
                await insertHogFlow(
                    hub.postgres,
                    new FixtureHogFlowBuilder()
                        .withTeamId(teamId1)
                        .withConversion(conversion as HogFlow['conversion'])
                        .build()
                )
            const propertyGoal = await insertWithConversion({ filters: [{ key: 'plan' }], bytecode: [] })
            const eventGoal = await insertWithConversion({ events: [{ filters: {} }], bytecode: [] })
            await insertWithConversion({ filters: [], events: [], bytecode: [] })

            expect(await manager.getHogFlowIdsWithWaitOrConversionForTeams([teamId1, teamId2])).toEqual({
                [teamId1]: expect.arrayContaining([withWait.id, propertyGoal.id, eventGoal.id]),
                [teamId2]: [],
            })
            expect((await manager.getHogFlowIdsWithWaitOrConversionForTeams([teamId1]))[teamId1]).toHaveLength(3)
            const flows = await manager.getHogFlowsWithWaitOrConversionForTeams([teamId1])
            expect(flows[teamId1].map((flow) => flow.id).sort()).toEqual(
                [withWait.id, propertyGoal.id, eventGoal.id].sort()
            )

            const edited = {
                ...hogFlows[0].actions[0],
                id: 'wait',
                type: 'wait_until_condition',
                config: waitStep.config,
            }
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                `UPDATE posthog_hogflow SET actions = actions || $2::jsonb WHERE id = $1`,
                [hogFlows[0].id, JSON.stringify([edited])],
                'testKey'
            )
            await hub.pubSub.publish(
                'reload-hog-flows',
                JSON.stringify({ teamId: teamId1, hogFlowIds: [hogFlows[0].id] })
            )

            await waitForExpect(async () =>
                expect((await manager.getHogFlowIdsWithWaitOrConversionForTeams([teamId1]))[teamId1]).toContain(
                    hogFlows[0].id
                )
            )
        })

        it('returns empty arrays for teams with no matching functions', async () => {
            const nonExistentTeamId = teamId2 + 1
            const result = await manager.getHogFlowIdsForTeams([nonExistentTeamId])
            expect(result[nonExistentTeamId]).toEqual([])
        })

        it.each(INVALID_TEAM_ID_KEYS)(
            'returns no ids for invalid team id %p without failing the valid team in the same load',
            async (key) => {
                const invalidTeamId = key as unknown as number
                const result = await manager.getHogFlowIdsForTeams([teamId1, invalidTeamId])

                expect(result[teamId1]).toHaveLength(2)
                expect(result[invalidTeamId]).toEqual([])
            }
        )

        it('handles archived hog flows', async () => {
            const originalResult = await manager.getHogFlowIdsForTeams([teamId1, teamId2])
            expect(originalResult[teamId1]).toHaveLength(2)

            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                `UPDATE posthog_hogflow SET status='archived', updated_at = NOW() WHERE id = $1`,
                [hogFlows[0].id],
                'testKey'
            )

            manager['onHogFlowsReloaded'](teamId1, [hogFlows[0].id])

            const result = await manager.getHogFlowIdsForTeams([teamId1])
            expect(result[teamId1]).toHaveLength(1)
            expect(result[teamId1]).not.toContain(hogFlows[0].id)
        })
    })

    describe('email design', () => {
        const emailValue = {
            to: { email: '{{ person.properties.email }}' },
            subject: 'Hi',
            html: '<p>Hi</p>',
            text: 'Hi',
        }
        const design = { body: { rows: [{ cells: [1] }] } }

        it.each([true, false])(
            'with loadWithoutEmailDesign=%s, reads email steps with or without their design and leaves other inputs alone',
            async (loadWithoutEmailDesign) => {
                manager = new HogFlowManagerService(
                    hub.postgres,
                    hub.pubSub,
                    hub.encryptedFields,
                    loadWithoutEmailDesign
                )
                const flow = await insertHogFlow(
                    hub.postgres,
                    new FixtureHogFlowBuilder()
                        .withTeamId(teamId1)
                        .withStatus('active')
                        .withWorkflow({
                            actions: {
                                trigger: { type: 'trigger', config: { type: 'event', filters: {} } },
                                webhook: {
                                    type: 'function',
                                    config: {
                                        template_id: 'template-webhook',
                                        inputs: { body: { value: { design: 'customer value' } } },
                                    },
                                },
                                email: {
                                    type: 'function_email',
                                    config: {
                                        template_id: 'template-email',
                                        inputs: { email: { value: { ...emailValue, design } } },
                                    },
                                },
                                text_email: {
                                    type: 'function_email',
                                    config: {
                                        template_id: 'template-email',
                                        inputs: { email: { value: ['not an object'] } },
                                    },
                                },
                                sandbox: {
                                    type: 'email_sandbox',
                                    config: { inputs: { email: { value: { ...emailValue, design } } } },
                                },
                                exit: { type: 'exit', config: {} },
                            },
                            edges: [],
                        } as any)
                        .build()
                )
                const inputsOf = (loaded: HogFlow | null): unknown[] =>
                    loaded!.actions.map((action) => (action.config as { inputs?: unknown }).inputs)
                const emailInputs = {
                    email: { value: loadWithoutEmailDesign ? emailValue : { ...emailValue, design } },
                }
                const expected = [
                    undefined,
                    { body: { value: { design: 'customer value' } } },
                    emailInputs,
                    { email: { value: ['not an object'] } },
                    emailInputs,
                    undefined,
                ]

                expect(inputsOf(await manager.getHogFlow(flow.id))).toEqual(expected)

                await hub.postgres.query(
                    PostgresUse.COMMON_WRITE,
                    `UPDATE posthog_hogflow SET name = 'Renamed' WHERE id = $1`,
                    [flow.id],
                    'testKey'
                )
                await publishReload(teamId1, [flow.id])
                const reloaded = await manager.getHogFlow(flow.id)
                expect(reloaded?.name).toBe('Renamed')
                expect(inputsOf(reloaded)).toEqual(expected)
            }
        )
    })

    describe('encrypted inputs', () => {
        it('decrypts and merges secret inputs into the matching action before execution', async () => {
            const flow = await insertHogFlow(
                hub.postgres,
                new FixtureHogFlowBuilder()
                    .withName('Flow with secret webhook')
                    .withTeamId(teamId1)
                    .withStatus('active')
                    .withWorkflow({
                        actions: {
                            trigger: { type: 'trigger', config: { type: 'event', filters: {} } },
                            send_webhook: {
                                type: 'function',
                                config: {
                                    template_id: 'template-webhook',
                                    inputs: { url: { value: 'https://example.com' } },
                                },
                            },
                            exit: { type: 'exit', config: {} },
                        },
                        edges: [
                            { from: 'trigger', to: 'send_webhook', type: 'continue' },
                            { from: 'send_webhook', to: 'exit', type: 'continue' },
                        ],
                    })
                    .build()
            )

            // The API stores secret inputs Fernet-encrypted, stripped out of the plaintext `actions`.
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                `UPDATE posthog_hogflow SET encrypted_inputs = $2 WHERE id = $1`,
                [
                    flow.id,
                    hub.encryptedFields.encrypt(
                        JSON.stringify({ send_webhook: { api_key: { value: 'super-secret-key' } } })
                    ),
                ],
                'testKey'
            )
            manager['onHogFlowsReloaded'](teamId1, [flow.id])

            const loaded = await manager.getHogFlow(flow.id)
            const action = loaded?.actions.find((a) => a.id === 'send_webhook')
            expect(action).not.toBeUndefined()

            // Secret folded back in alongside the untouched plaintext input, keyed by action id.
            expect((action!.config as { inputs: Record<string, unknown> }).inputs).toEqual({
                url: { value: 'https://example.com' },
                api_key: { value: 'super-secret-key' },
            })
            // The ciphertext blob never rides along on the in-memory flow.
            expect(loaded).not.toHaveProperty('encrypted_inputs')
        })

        it('re-merges a webhook trigger secret into hogFlow.trigger, not just the trigger action', async () => {
            const flow = await insertHogFlow(
                hub.postgres,
                new FixtureHogFlowBuilder()
                    .withName('Webhook-triggered flow')
                    .withTeamId(teamId1)
                    .withStatus('active')
                    .withWorkflow({
                        actions: {
                            trigger: {
                                type: 'trigger',
                                config: { type: 'webhook', template_id: 'template-source-webhook', inputs: {} },
                            },
                            exit: { type: 'exit', config: {} },
                        },
                        edges: [{ from: 'trigger', to: 'exit', type: 'continue' }],
                    })
                    .build()
            )

            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                `UPDATE posthog_hogflow SET encrypted_inputs = $2 WHERE id = $1`,
                [
                    flow.id,
                    hub.encryptedFields.encrypt(
                        JSON.stringify({ trigger: { auth_header: { value: 'Bearer secret' } } })
                    ),
                ],
                'testKey'
            )
            manager['onHogFlowsReloaded'](teamId1, [flow.id])

            const loaded = await manager.getHogFlow(flow.id)
            // The source-webhook consumer builds its function from hogFlow.trigger, so the secret must
            // land there too or a webhook trigger would run without its configured auth header.
            expect((loaded!.trigger as { inputs: Record<string, unknown> }).inputs).toEqual({
                auth_header: { value: 'Bearer secret' },
            })
        })

        it('lets the encrypted value take precedence over plaintext left in actions', async () => {
            const flow = await insertHogFlow(
                hub.postgres,
                new FixtureHogFlowBuilder()
                    .withName('Flow with plaintext and encrypted secret')
                    .withTeamId(teamId1)
                    .withStatus('active')
                    .withWorkflow({
                        actions: {
                            trigger: { type: 'trigger', config: { type: 'event', filters: {} } },
                            // A row not yet re-saved since encryption shipped: the secret still sits in plaintext here...
                            send_webhook: {
                                type: 'function',
                                config: {
                                    template_id: 'template-webhook',
                                    inputs: { api_key: { value: 'stale-plaintext' } },
                                },
                            },
                            exit: { type: 'exit', config: {} },
                        },
                        edges: [
                            { from: 'trigger', to: 'send_webhook', type: 'continue' },
                            { from: 'send_webhook', to: 'exit', type: 'continue' },
                        ],
                    })
                    .build()
            )

            // ...and also in the encrypted column with the current value.
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                `UPDATE posthog_hogflow SET encrypted_inputs = $2 WHERE id = $1`,
                [
                    flow.id,
                    hub.encryptedFields.encrypt(JSON.stringify({ send_webhook: { api_key: { value: 'current' } } })),
                ],
                'testKey'
            )
            manager['onHogFlowsReloaded'](teamId1, [flow.id])

            const loaded = await manager.getHogFlow(flow.id)
            const action = loaded?.actions.find((a) => a.id === 'send_webhook')
            expect((action!.config as { inputs: Record<string, unknown> }).inputs).toEqual({
                api_key: { value: 'current' },
            })
        })

        it('keeps the flow (fail-open) when encrypted_inputs cannot be decrypted', async () => {
            const flow = await insertHogFlow(
                hub.postgres,
                new FixtureHogFlowBuilder()
                    .withName('Undecryptable flow')
                    .withTeamId(teamId1)
                    .withStatus('active')
                    .build()
            )

            // Not valid Fernet ciphertext (e.g. key skew / corruption): decrypt throws internally.
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                `UPDATE posthog_hogflow SET encrypted_inputs = $2 WHERE id = $1`,
                [flow.id, 'not-a-valid-fernet-token'],
                'testKey'
            )
            manager['onHogFlowsReloaded'](teamId1, [flow.id])

            // The whole flow load must not throw - the flow is returned, just without its secrets.
            const loaded = await manager.getHogFlow(flow.id)
            expect(loaded).not.toBeNull()
            expect(loaded).not.toHaveProperty('encrypted_inputs')
        })

        it.each<{ name: string; actions: unknown }>([
            { name: 'actions is not a list', actions: { trigger: { type: 'trigger' } } },
            { name: 'actions holds a null entry', actions: [null] },
            {
                name: 'the trigger action has a null config',
                actions: [{ id: 'trigger', type: 'trigger', config: null }],
            },
        ])(
            'leaves out a flow whose secrets cannot be merged when $name, and loads the rest of its batch',
            async ({ actions }) => {
                // Served without its secrets, a webhook trigger would skip its auth header check.
                const flow = await insertHogFlow(
                    hub.postgres,
                    new FixtureHogFlowBuilder()
                        .withName('Flow that cannot take its secrets')
                        .withTeamId(teamId1)
                        .withStatus('active')
                        .build()
                )
                await hub.postgres.query(
                    PostgresUse.COMMON_WRITE,
                    `UPDATE posthog_hogflow SET encrypted_inputs = $2, actions = $3::jsonb WHERE id = $1`,
                    [
                        flow.id,
                        hub.encryptedFields.encrypt(
                            JSON.stringify({ trigger: { auth_header: { value: 'Bearer secret' } } })
                        ),
                        JSON.stringify(actions),
                    ],
                    'testKey'
                )
                manager['onHogFlowsReloaded'](teamId1, [flow.id])

                const loaded = await manager.getHogFlows([flow.id, hogFlows[0].id])

                expect(loaded[flow.id]).toBeNull()
                expect(loaded[hogFlows[0].id]?.id).toBe(hogFlows[0].id)
            }
        )
    })
})
