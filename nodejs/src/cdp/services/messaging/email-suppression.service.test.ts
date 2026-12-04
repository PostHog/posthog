import { Client } from 'pg'
import { Registry, register } from 'prom-client'

import { defaultConfig } from '~/common/config/config'
import { DependencyUnavailableError } from '~/common/utils/db/error'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { PostgresRouter, PostgresUse } from '~/common/utils/db/postgres'
import { createTeam, createTestTeamFixture } from '~/tests/helpers/sql'
import { INVALID_TEAM_ID_KEYS } from '~/tests/helpers/team'
import { Hub, Team } from '~/types'

import {
    EmailSuppressionService,
    SuppressionLookupError,
    SuppressionWriteOptions,
    emailSuppressionConfigFromEnv,
} from './email-suppression.service'
import { SES_NOTIFICATIONS_PER_BATCH } from './helpers/ses'

interface SuppressionRow {
    identifier: string
    source: string
    suppressed: boolean
    transient_bounce_count: number
    last_bounce_diagnostic: string | null
    deleted: boolean
}

describe('EmailSuppressionService', () => {
    let hub: Hub
    let team: Team
    let originalThresholdEnv: string | undefined

    beforeEach(async () => {
        hub = await createHub()
        team = (await createTestTeamFixture(hub.postgres)).team
        originalThresholdEnv = process.env.EMAIL_SUPPRESSION_TRANSIENT_BOUNCE_THRESHOLD
    })

    afterEach(async () => {
        if (originalThresholdEnv === undefined) {
            delete process.env.EMAIL_SUPPRESSION_TRANSIENT_BOUNCE_THRESHOLD
        } else {
            process.env.EMAIL_SUPPRESSION_TRANSIENT_BOUNCE_THRESHOLD = originalThresholdEnv
        }
        await closeHub(hub)
    })

    const readRow = async (email: string): Promise<SuppressionRow | undefined> => {
        const res = await hub.postgres.query<SuppressionRow>(
            PostgresUse.COMMON_READ,
            `SELECT identifier, source, suppressed, transient_bounce_count, last_bounce_diagnostic, deleted
             FROM posthog_messagesuppression
             WHERE team_id = $1 AND identifier = $2`,
            [team.id, email],
            'test-read-suppression'
        )
        return res.rows[0]
    }

    describe('recordTransientBounces (threshold=3)', () => {
        beforeEach(() => {
            // Threshold=3 gives a clean boundary: 2 bounces must not flip, 3 must.
            process.env.EMAIL_SUPPRESSION_TRANSIENT_BOUNCE_THRESHOLD = '3'
        })

        const batch = Array.from({ length: SES_NOTIFICATIONS_PER_BATCH }, (_, i) => `event-${i}`)

        it.each<[string, (string | undefined)[], number, boolean]>([
            ['below threshold — 2 consecutive bounces stay unsuppressed', ['a', 'b'], 2, false],
            ['at threshold — the 3rd consecutive bounce flips suppressed', ['a', 'b', 'c'], 3, true],
            ['a redelivered bounce counts once', ['a', 'b', 'b', 'b'], 2, false],
            ['a replayed batch counts each bounce once', ['a', 'b', 'a', 'b'], 2, false],
            ['bounces without an event id each count', [undefined, undefined, undefined], 3, true],
            ['a replayed full batch counts each bounce once', [...batch, ...batch], SES_NOTIFICATIONS_PER_BATCH, true],
            [
                'a bounce older than the last batch of ids counts again',
                [...batch, 'event-new', batch[0]],
                SES_NOTIFICATIONS_PER_BATCH + 2,
                true,
            ],
        ])('%s', async (_label, eventIds, expectedCount, expectedSuppressed) => {
            const svc = new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv())
            const email = 'flaky@example.com'
            for (const eventId of eventIds) {
                await svc.recordTransientBounces(team.id, [email], 'temp', undefined, { eventId })
            }
            expect(await readRow(email)).toMatchObject({
                identifier: email,
                source: 'BOUNCE',
                transient_bounce_count: expectedCount,
                suppressed: expectedSuppressed,
                deleted: false,
            })
        })
    })

    describe('recordDeliveries', () => {
        beforeEach(() => {
            process.env.EMAIL_SUPPRESSION_TRANSIENT_BOUNCE_THRESHOLD = '5'
        })

        it('resets the counter after a successful delivery so a transient outage does not accumulate', async () => {
            const svc = new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv())
            const email = 'temporarily-unreachable@example.com'

            await svc.recordTransientBounces(team.id, [email], 'temp')
            await svc.recordTransientBounces(team.id, [email], 'temp')
            expect((await readRow(email))?.transient_bounce_count).toBe(2)

            // Newer delivery timestamp than the just-recorded bounces.
            const newerTimestamp = new Date(Date.now() + 60 * 1000).toISOString()
            await svc.recordDeliveries(team.id, [email], newerTimestamp)
            expect(await readRow(email)).toMatchObject({
                transient_bounce_count: 0,
                suppressed: false,
            })
        })

        it('does not reset the counter when the delivery is missing a timestamp (fail closed)', async () => {
            // Guards against a caller that forgets to pass the delivery timestamp — without one we
            // can't prove the delivery is newer than the last bounce, so we leave the counter alone.
            const svc = new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv())
            const email = 'no-timestamp@example.com'

            await svc.recordTransientBounces(team.id, [email], 'temp')
            expect((await readRow(email))?.transient_bounce_count).toBe(1)

            await svc.recordDeliveries(team.id, [email])
            expect((await readRow(email))?.transient_bounce_count).toBe(1)
        })

        it('treats a timestamp Postgres cannot read as missing, so it fails no write', async () => {
            // The cast error quotes the text, and "ECONNRESET" would read as a lost connection.
            const svc = new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv())
            const email = 'unreadable-timestamp@example.com'
            await svc.recordTransientBounces(team.id, [email], 'temp')

            await svc.recordDeliveries(team.id, [email], 'ECONNRESET', { clearGlobal: true, throwOnFailure: true })

            expect((await readRow(email))?.transient_bounce_count).toBe(1)
        })

        it('ignores a delivery older than the last bounce (out-of-order events)', async () => {
            // Guards against SES delivery + bounce notifications for different sends arriving in any
            // order — a late delivery for an older send must not erase a fresh bounce.
            const svc = new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv())
            const email = 'flaky@example.com'

            await svc.recordTransientBounces(team.id, [email], 'temp')
            const rowAfterBounce = await readRow(email)
            expect(rowAfterBounce?.transient_bounce_count).toBe(1)

            // Delivery timestamp is 1 hour before the bounce we just recorded.
            const olderTimestamp = new Date(Date.now() - 60 * 60 * 1000).toISOString()
            await svc.recordDeliveries(team.id, [email], olderTimestamp)

            expect((await readRow(email))?.transient_bounce_count).toBe(1)
        })

        it('resets the counter when the delivery is newer than the last bounce', async () => {
            const svc = new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv())
            const email = 'legit-recovering@example.com'

            await svc.recordTransientBounces(team.id, [email], 'temp')
            expect((await readRow(email))?.transient_bounce_count).toBe(1)

            const futureTimestamp = new Date(Date.now() + 60 * 60 * 1000).toISOString()
            await svc.recordDeliveries(team.id, [email], futureTimestamp)

            expect((await readRow(email))?.transient_bounce_count).toBe(0)
        })

        it.each([
            [
                'an old bounce, then the delivery that followed it, resets',
                [
                    ['bounce', 2],
                    ['delivery', 1],
                ],
                0,
                'temp 2',
                true,
            ],
            [
                'a team outside the allowlist stamps the write time, so the older delivery does not reset',
                [
                    ['bounce', 2],
                    ['delivery', 1],
                ],
                1,
                'temp 2',
                false,
            ],
            [
                'a late bounce does not move the last bounce back, so an older delivery cannot reset',
                [
                    ['bounce', 1],
                    ['bounce', 3],
                    ['delivery', 2],
                ],
                2,
                'temp 1',
                true,
            ],
            [
                'a bounce without a parseable time falls back to now',
                [
                    ['bounce', 'not-a-timestamp'],
                    ['delivery', 1],
                ],
                1,
                'temp not-a-timestamp',
                true,
            ],
        ] as const)('%s', async (_label, events, expectedCount, expectedDiagnostic, teamUsesEventTime) => {
            const svc = new EmailSuppressionService(hub.postgres, {
                ...emailSuppressionConfigFromEnv(),
                softBounceEventTimeTeams: teamUsesEventTime ? String(team.id) : '',
            })
            const email = 'replayed@example.com'
            const hoursAgo = (offset: number | string): string =>
                typeof offset === 'string' ? offset : new Date(Date.now() - offset * 60 * 60 * 1000).toISOString()

            for (const [kind, offset] of events) {
                if (kind === 'bounce') {
                    await svc.recordTransientBounces(team.id, [email], `temp ${offset}`, hoursAgo(offset))
                } else {
                    await svc.recordDeliveries(team.id, [email], hoursAgo(offset))
                }
            }

            expect(await readRow(email)).toMatchObject({
                transient_bounce_count: expectedCount,
                last_bounce_diagnostic: expectedDiagnostic,
            })
        })
    })

    describe('recordHardBounces', () => {
        beforeEach(() => {
            // Threshold irrelevant — hard bounces suppress on the first hit.
            process.env.EMAIL_SUPPRESSION_TRANSIENT_BOUNCE_THRESHOLD = '5'
        })

        it('suppresses immediately with source=BOUNCE and the diagnostic captured', async () => {
            const svc = new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv())
            const email = 'permanent-fail@example.com'
            await svc.recordHardBounces(team.id, [email], 'smtp; 550 5.1.1 user unknown')

            expect(await readRow(email)).toMatchObject({
                identifier: email,
                source: 'BOUNCE',
                suppressed: true,
                transient_bounce_count: 0,
                deleted: false,
            })
        })

        const unstorable = ['nul\u0000@example.com', `${'x'.repeat(520)}@example.com`]

        it.each<
            [string, (svc: EmailSuppressionService, email: string) => Promise<void>, (email: string) => Promise<void>]
        >([
            [
                'a hard bounce',
                (svc, email) => svc.recordHardBounces(team.id, [email, ...unstorable]),
                async (email) => expect(await readRow(email)).toMatchObject({ suppressed: true }),
            ],
            [
                'a soft bounce',
                (svc, email) => svc.recordTransientBounces(team.id, [email, ...unstorable], 'temp'),
                async (email) => expect(await readRow(email)).toMatchObject({ transient_bounce_count: 1 }),
            ],
            [
                'a complaint',
                (svc, email) => svc.recordComplaints(team.id, [email, ...unstorable], 'abuse'),
                async (email) => expect(await readRow(email)).toMatchObject({ source: 'COMPLAINT', suppressed: true }),
            ],
            [
                'a delivery',
                async (svc, email) => {
                    await svc.recordTransientBounces(team.id, [email], 'temp')
                    await svc.recordDeliveries(
                        team.id,
                        [email, ...unstorable],
                        new Date(Date.now() + 60_000).toISOString()
                    )
                },
                async (email) => expect(await readRow(email)).toMatchObject({ transient_bounce_count: 0 }),
            ],
            [
                'a global hard bounce',
                (svc, email) => svc.recordGlobalHardBounces([email, ...unstorable]),
                async (email) => {
                    const enforcing = new EmailSuppressionService(hub.postgres, {
                        ...emailSuppressionConfigFromEnv(),
                        globalHardBounceEnforce: true,
                    })
                    expect(await enforcing.isSuppressed(team.id, email, { transactional: true })).toBe(true)
                },
            ],
        ])('records the other addresses of %s that names one Postgres cannot store', async (_label, record, check) => {
            const svc = new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv())
            const email = `deliverable-sibling-${team.id}@example.com`

            await record(svc, email)

            await check(email)
        })

        it.each<[string, (svc: EmailSuppressionService, email: string) => Promise<void>, boolean]>([
            [
                'a hard bounce diagnostic',
                (svc, email) => svc.recordHardBounces(team.id, [email], 'smtp; 550\u0000 user unknown'),
                true,
            ],
            [
                'a soft bounce diagnostic',
                (svc, email) => svc.recordTransientBounces(team.id, [email], 'smtp; 421\u0000 try later'),
                false,
            ],
            [
                'a soft bounce event id',
                (svc, email) =>
                    svc.recordTransientBounces(team.id, [email], 'temp', undefined, { eventId: 'event\u0000id' }),
                false,
            ],
            ['a complaint feedback type', (svc, email) => svc.recordComplaints(team.id, [email], 'abuse\u0000'), true],
        ])('records the address of a notice with a NUL byte in %s', async (_label, record, expectedSuppressed) => {
            const svc = new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv())
            const email = 'nul-text@example.com'

            await record(svc, email)

            expect(await readRow(email)).toMatchObject({ identifier: email, suppressed: expectedSuppressed })
        })

        it('escalates an unsuppressed BOUNCE counter to suppressed when a hard bounce lands', async () => {
            const svc = new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv())
            const email = 'escalating@example.com'
            // Two soft bounces — below threshold, still unsuppressed.
            await svc.recordTransientBounces(team.id, [email], 'temp')
            await svc.recordTransientBounces(team.id, [email], 'temp')
            expect(await readRow(email)).toMatchObject({ suppressed: false, transient_bounce_count: 2 })

            await svc.recordHardBounces(team.id, [email], 'smtp; 550 5.1.1 user unknown')
            expect(await readRow(email)).toMatchObject({
                suppressed: true,
                // Counter is history; we keep it. Hard bounce is now the operative reason.
                transient_bounce_count: 2,
            })
        })

        it('does not override a MANUAL entry (user-managed rows are authoritative)', async () => {
            const email = 'user-managed@example.com'
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                `INSERT INTO posthog_messagesuppression
                    (id, team_id, identifier, source, reason, transient_bounce_count,
                     suppressed, suppressed_at, deleted, created_at, updated_at)
                 VALUES (gen_random_uuid(), $1, $2, 'MANUAL', 'Manually added', 0,
                     true, NOW(), false, NOW(), NOW())`,
                [team.id, email],
                'test-insert-manual'
            )

            const svc = new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv())
            await svc.recordHardBounces(team.id, [email], 'smtp; 550 5.1.1 user unknown')

            expect(await readRow(email)).toMatchObject({
                source: 'MANUAL',
                suppressed: true,
            })
            // The reason must not be overwritten to the auto-suppressed one.
            const detail = await hub.postgres.query<{ reason: string }>(
                PostgresUse.COMMON_READ,
                `SELECT reason FROM posthog_messagesuppression WHERE team_id = $1 AND identifier = $2`,
                [team.id, email],
                'test-read-reason'
            )
            expect(detail.rows[0].reason).toBe('Manually added')
        })
    })

    describe('recordComplaints', () => {
        it('suppresses immediately with source=COMPLAINT and the feedback type in the reason', async () => {
            const svc = new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv())
            const email = 'reporter@example.com'
            await svc.recordComplaints(team.id, [email], 'abuse')

            expect(await readRow(email)).toMatchObject({
                identifier: email,
                source: 'COMPLAINT',
                suppressed: true,
                transient_bounce_count: 0,
                deleted: false,
            })
            const detail = await hub.postgres.query<{ reason: string }>(
                PostgresUse.COMMON_READ,
                `SELECT reason FROM posthog_messagesuppression WHERE team_id = $1 AND identifier = $2`,
                [team.id, email],
                'test-read-complaint-reason'
            )
            expect(detail.rows[0].reason).toBe('Auto-suppressed after a spam complaint (feedback type: abuse)')
        })

        it('re-keys an unsuppressed BOUNCE counter to COMPLAINT when a complaint lands', async () => {
            process.env.EMAIL_SUPPRESSION_TRANSIENT_BOUNCE_THRESHOLD = '5'
            const svc = new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv())
            const email = 'bounced-then-reported@example.com'
            await svc.recordTransientBounces(team.id, [email], 'temp')
            expect(await readRow(email)).toMatchObject({ source: 'BOUNCE', suppressed: false })

            await svc.recordComplaints(team.id, [email])
            expect(await readRow(email)).toMatchObject({
                source: 'COMPLAINT',
                suppressed: true,
                // Counter is history; we keep it. The complaint is now the operative reason.
                transient_bounce_count: 1,
            })
        })

        it('does not override a MANUAL entry (user-managed rows are authoritative)', async () => {
            const email = 'user-managed@example.com'
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                `INSERT INTO posthog_messagesuppression
                    (id, team_id, identifier, source, reason, transient_bounce_count,
                     suppressed, suppressed_at, deleted, created_at, updated_at)
                 VALUES (gen_random_uuid(), $1, $2, 'MANUAL', 'Manually added', 0,
                     true, NOW(), false, NOW(), NOW())`,
                [team.id, email],
                'test-insert-manual'
            )

            const svc = new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv())
            await svc.recordComplaints(team.id, [email], 'abuse')

            expect(await readRow(email)).toMatchObject({ source: 'MANUAL', suppressed: true })
            const detail = await hub.postgres.query<{ reason: string }>(
                PostgresUse.COMMON_READ,
                `SELECT reason FROM posthog_messagesuppression WHERE team_id = $1 AND identifier = $2`,
                [team.id, email],
                'test-read-reason'
            )
            expect(detail.rows[0].reason).toBe('Manually added')
        })

        it.each(['hard', 'transient'] as const)(
            'keeps source and reason on a complaint row when a later %s bounce lands',
            async (bounceType) => {
                // Threshold=1 so one soft bounce crosses it. Above 1 the transient path never
                // reaches the branch that rewrites the reason, and the case would prove nothing.
                process.env.EMAIL_SUPPRESSION_TRANSIENT_BOUNCE_THRESHOLD = '1'
                const svc = new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv())
                const email = `complained-then-${bounceType}@example.com`
                const diagnostic = 'smtp; 550 5.1.1 user unknown'

                await svc.recordComplaints(team.id, [email], 'abuse')
                await (bounceType === 'hard'
                    ? svc.recordHardBounces(team.id, [email], diagnostic)
                    : svc.recordTransientBounces(team.id, [email], diagnostic))

                expect(await readRow(email)).toMatchObject({ source: 'COMPLAINT', suppressed: true })
                const detail = await hub.postgres.query<{ reason: string; last_bounce_diagnostic: string }>(
                    PostgresUse.COMMON_READ,
                    `SELECT reason, last_bounce_diagnostic FROM posthog_messagesuppression
                     WHERE team_id = $1 AND identifier = $2`,
                    [team.id, email],
                    'test-read-complaint-then-bounce'
                )
                // Without the precedence the row would read as a bounce suppression while still
                // tagged COMPLAINT.
                expect(detail.rows[0].reason).toBe('Auto-suppressed after a spam complaint (feedback type: abuse)')
                // The bounce is still recorded, just not as the row's headline reason.
                expect(detail.rows[0].last_bounce_diagnostic).toBe(diagnostic)
            }
        )
    })

    describe('transactional email to a suppressed address', () => {
        it.each([
            ['a complaint alone lets it through', ['complaint'], false],
            ['soft bounces up to the threshold let it through', ['soft', 'soft', 'soft'], false],
            ['soft bounces after a complaint let it through', ['complaint', 'soft', 'soft', 'soft'], false],
            ['a hard bounce blocks it', ['hard'], true],
            ['a hard bounce after the complaint blocks it', ['complaint', 'hard'], true],
            ['a hard bounce before the complaint blocks it', ['hard', 'complaint'], true],
            ['a hard bounce after soft bounces blocks it', ['soft', 'soft', 'soft', 'hard'], true],
            ['a hard bounce on a manual entry blocks it', ['manual', 'hard'], true],
            ['a complaint after a legacy hard bounce still blocks it', ['legacy-hard', 'complaint'], true],
            ['soft bounces after a legacy hard bounce still block it', ['legacy-hard', 'soft', 'soft', 'soft'], true],
        ] as const)('%s', async (_label, steps, blocked) => {
            process.env.EMAIL_SUPPRESSION_TRANSIENT_BOUNCE_THRESHOLD = '3'
            const svc = new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv())
            const email = 'suppressed@example.com'

            for (const step of steps) {
                if (step === 'manual') {
                    await hub.postgres.query(
                        PostgresUse.COMMON_WRITE,
                        `INSERT INTO posthog_messagesuppression
                            (id, team_id, identifier, source, reason, transient_bounce_count,
                             suppressed, suppressed_at, deleted, created_at, updated_at)
                         VALUES (gen_random_uuid(), $1, $2, 'MANUAL', 'test row', 0,
                             true, NOW(), false, NOW(), NOW())`,
                        [team.id, email],
                        'test-insert-manual-suppression'
                    )
                } else if (step === 'legacy-hard') {
                    // A row written before `hard_bounced_at` existed: the mark is only in the reason.
                    await hub.postgres.query(
                        PostgresUse.COMMON_WRITE,
                        `INSERT INTO posthog_messagesuppression
                            (id, team_id, identifier, source, reason, transient_bounce_count,
                             suppressed, suppressed_at, deleted, created_at, updated_at)
                         VALUES (gen_random_uuid(), $1, $2, 'BOUNCE', 'Auto-suppressed after a hard bounce', 0,
                             true, NOW(), false, NOW(), NOW())`,
                        [team.id, email],
                        'test-insert-legacy-hard-suppression'
                    )
                } else if (step === 'complaint') {
                    await svc.recordComplaints(team.id, [email], 'abuse')
                } else if (step === 'hard') {
                    await svc.recordHardBounces(team.id, [email], 'smtp; 550 5.1.1 user unknown')
                } else if (step === 'soft') {
                    await svc.recordTransientBounces(team.id, [email], 'smtp; 421 try again later')
                } else {
                    // Bounces stamp last_bounce_at with NOW(), so a delivery has to be newer than that.
                    await svc.recordDeliveries(team.id, [email], new Date(Date.now() + 60_000).toISOString())
                }
            }

            expect(await svc.isSuppressed(team.id, email, { transactional: true })).toBe(blocked)
            expect(await svc.isSuppressed(team.id, email)).toBe(true)
        })
    })

    describe('global hard-bounce list', () => {
        const newService = (globalHardBounceEnforce: boolean): EmailSuppressionService =>
            new EmailSuppressionService(hub.postgres, { ...emailSuppressionConfigFromEnv(), globalHardBounceEnforce })

        // The list is instance-global and outlives each test's team, so every test uses its own address.
        const bounceForAnotherTeam = async (email: string): Promise<number> => {
            const otherTeamId = await createTeam(hub.postgres, team.organization_id)
            const svc = newService(true)
            await svc.recordHardBounces(otherTeamId, [email], 'smtp; 550 5.1.1 user unknown')
            await svc.recordGlobalHardBounces([email])
            return otherTeamId
        }

        it.each([
            ['shadow', false, false, undefined],
            ['enforce', true, true, 'BOUNCE'],
        ] as const)(
            'in %s mode, another team bouncing the address blocks it: %s',
            async (mode, enforce, blocked, source) => {
                const email = `gone-${mode}-${team.id}@example.com`
                await bounceForAnotherTeam(email)

                const svc = newService(enforce)
                expect(await svc.isSuppressed(team.id, email, { transactional: true })).toBe(blocked)
                expect((await readRow(email))?.source).toBe(source)
            }
        )

        // A row that only counts soft bounces is not on the team's list, so unlike a removal it must not lift the
        // global block.
        it.each([
            ['the team removed the address', 'removed', false],
            ['a later delivery cleared the entry', 'delivered', false],
            ['the team only counts soft bounces from the address', 'counting', true],
        ] as const)('decides the send by the global list when %s', async (_label, step, blocked) => {
            const email = `back-${step}-${team.id}@example.com`
            const otherTeamId = await bounceForAnotherTeam(email)

            if (step === 'removed') {
                await hub.postgres.query(
                    PostgresUse.COMMON_WRITE,
                    `INSERT INTO posthog_messagesuppression
                        (id, team_id, identifier, source, reason, transient_bounce_count,
                         suppressed, suppressed_at, deleted, created_at, updated_at)
                     VALUES (gen_random_uuid(), $1, $2, 'BOUNCE', NULL, 0, false, NULL, true, NOW(), NOW())`,
                    [team.id, email],
                    'test-insert-removed-suppression'
                )
            } else if (step === 'counting') {
                process.env.EMAIL_SUPPRESSION_TRANSIENT_BOUNCE_THRESHOLD = '3'
                const svc = newService(true)
                await svc.recordTransientBounces(team.id, [email], 'temp', undefined, { eventId: 'first' })
                await svc.recordTransientBounces(team.id, [email], 'temp', undefined, { eventId: 'second' })
                expect(await readRow(email)).toMatchObject({
                    suppressed: false,
                    deleted: false,
                    transient_bounce_count: 2,
                })
            } else {
                // Bounces stamp last_bounced_at with NOW(), so a delivery has to be newer than that.
                await newService(true).recordDeliveries(
                    otherTeamId,
                    [email],
                    new Date(Date.now() + 60_000).toISOString(),
                    {
                        clearGlobal: true,
                    }
                )
            }

            expect(await newService(false).isSuppressed(team.id, email)).toBe(false)
            expect(await newService(true).isSuppressed(team.id, email)).toBe(blocked)
        })

        it.each([
            ['shadow', false],
            ['enforce', true],
        ] as const)(
            'in %s mode, a global list read that times out holds the send until a retry reads the list: %s',
            async (mode, enforce) => {
                const email = `unread-${mode}-${team.id}@example.com`
                await bounceForAnotherTeam(email)
                const databaseUrl = new URL(defaultConfig.DATABASE_URL)
                databaseUrl.searchParams.set('options', '-c lock_timeout=100')
                const reader = new PostgresRouter({
                    ...defaultConfig,
                    DATABASE_URL: databaseUrl.toString(),
                    DATABASE_READONLY_URL: '',
                })
                const service = new EmailSuppressionService(reader, {
                    ...emailSuppressionConfigFromEnv(),
                    globalHardBounceEnforce: enforce,
                })
                const lockHolder = new Client({ connectionString: defaultConfig.DATABASE_URL })
                lockHolder.on('error', () => undefined)
                await lockHolder.connect()
                try {
                    await lockHolder.query('BEGIN')
                    await lockHolder.query(`SET LOCAL idle_in_transaction_session_timeout = '10s'`)
                    await lockHolder.query('LOCK TABLE posthog_emailhardbounce IN ACCESS EXCLUSIVE MODE')

                    const lookup = service.isSuppressed(team.id, email, { transactional: true })
                    if (enforce) {
                        await expect(lookup).rejects.toBeInstanceOf(SuppressionLookupError)
                    } else {
                        await expect(lookup).resolves.toBe(false)
                    }

                    await lockHolder.query('COMMIT')
                    expect(await service.isSuppressed(team.id, email, { transactional: true })).toBe(enforce)
                } finally {
                    await lockHolder.end()
                    await reader.end()
                }
            }
        )

        it.each([
            ['bounced once, an hour ago', 1 / 24, 1 / 24, true],
            ['bounced once, two days ago', 2, 2, false],
            ['bounced for ten days, last five days ago', 15, 5, true],
            ['bounced for two months, last fifteen days ago', 75, 15, false],
        ] as const)(
            'holds an entry for as long as the address has been bouncing, up to 14 days: %s',
            async (_label, firstDaysAgo, lastDaysAgo, blocked) => {
                const email = `held-${firstDaysAgo}-${lastDaysAgo}-${team.id}@example.com`
                await hub.postgres.query(
                    PostgresUse.COMMON_WRITE,
                    `INSERT INTO posthog_emailhardbounce (email, first_bounced_at, last_bounced_at)
                     VALUES ($1, NOW() - $2 * INTERVAL '1 day', NOW() - $3 * INTERVAL '1 day')`,
                    [email, firstDaysAgo, lastDaysAgo],
                    'test-insert-global-hard-bounce'
                )

                expect(await newService(true).isSuppressed(team.id, email, { transactional: true })).toBe(blocked)
            }
        )

        it("blocks transactional email when the team's own entry only blocks other email", async () => {
            const email = `complained-${team.id}@example.com`
            await bounceForAnotherTeam(email)
            const svc = newService(true)
            await svc.recordComplaints(team.id, [email], 'abuse')

            expect(await svc.isSuppressed(team.id, email, { transactional: true })).toBe(true)
        })

        const HOUR = 60 * 60_000
        const DAY = 24 * HOUR
        // Steps run in processing order. Each age is how long ago SES saw the event, and no age means no SES timestamp.
        it.each([
            [
                'a delivery newer than the bounce',
                [
                    ['bounce', 2 * HOUR],
                    ['delivery', HOUR],
                ],
                false,
            ],
            [
                'a bounce older than a delivery, processed after it',
                [
                    ['bounce', 3 * HOUR],
                    ['delivery', HOUR],
                    ['bounce', 2 * HOUR],
                ],
                false,
            ],
            [
                'a bounce newer than the delivery',
                [
                    ['bounce', 3 * HOUR],
                    ['delivery', HOUR],
                    ['bounce', HOUR / 2],
                ],
                true,
            ],
            [
                'a bounce with no timestamp after a delivery',
                [['bounce', 3 * HOUR], ['delivery', HOUR], ['bounce']],
                true,
            ],
            [
                'a delivery at the same time as the bounce',
                [
                    ['bounce', HOUR],
                    ['delivery', HOUR],
                ],
                true,
            ],
            [
                'a bounce after a delivery that broke a long bounce run',
                [
                    ['bounce', 10 * DAY],
                    ['bounce', 9 * DAY],
                    ['delivery', 8 * DAY],
                    ['bounce', 2 * DAY],
                ],
                false,
            ],
        ] as [string, [('bounce' | 'delivery')?, number?][], boolean][])(
            'orders bounces and deliveries by when SES saw them: %s',
            async (label, steps, blocked) => {
                const email = `ordered-${label.replace(/\W+/g, '-')}-${team.id}@example.com`
                const svc = newService(true)
                const now = Date.now()
                for (const [kind, ago] of steps) {
                    const at = ago === undefined ? undefined : new Date(now - ago).toISOString()
                    if (kind === 'bounce') {
                        await svc.recordGlobalHardBounces([email], at)
                    } else {
                        await svc.recordDeliveries(team.id, [email], at, { clearGlobal: true })
                    }
                }

                expect(await newService(true).isSuppressed(team.id, email)).toBe(blocked)
            }
        )

        const lapseGlobalEntry = async (email: string): Promise<void> => {
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                `UPDATE posthog_emailhardbounce
                 SET first_bounced_at = NOW() - INTERVAL '3 days', last_bounced_at = NOW() - INTERVAL '2 days'
                 WHERE email = $1`,
                [email],
                'test-lapse-global-hard-bounce'
            )
        }

        it.each([
            ['a delivery clears the global entry after no other event', 'delivery', false],
            ['a delivery clears the global entry after a delayed soft bounce for an earlier send', 'delivery', true],
            ['the global entry lapses', 'lapse', false],
        ] as const)("releases a team's copied block once %s", async (_label, clearedBy, softBounce) => {
            const email = `recovered-${clearedBy}-${softBounce ? 'soft' : 'plain'}-${team.id}@example.com`
            const otherTeamId = await bounceForAnotherTeam(email)
            expect(await newService(true).isSuppressed(team.id, email)).toBe(true)
            expect(await newService(true).isSuppressed(team.id, email)).toBe(true)
            if (softBounce) {
                await newService(true).recordTransientBounces(team.id, [email], 'smtp; 421 try again later')
            }

            if (clearedBy === 'lapse') {
                await lapseGlobalEntry(email)
            } else {
                await newService(true).recordDeliveries(
                    otherTeamId,
                    [email],
                    new Date(Date.now() + 60_000).toISOString(),
                    {
                        clearGlobal: true,
                    }
                )
            }

            expect(await newService(true).isSuppressed(team.id, email, { transactional: true })).toBe(false)
            expect(await readRow(email)).toMatchObject({ suppressed: false, deleted: false })
        })

        it("keeps the team's own hard bounce once the global entry lapses", async () => {
            const email = `own-bounce-${team.id}@example.com`
            await bounceForAnotherTeam(email)
            await newService(true).recordHardBounces(team.id, [email], 'smtp; 550 5.1.1 user unknown')
            await lapseGlobalEntry(email)

            expect(await newService(true).isSuppressed(team.id, email, { transactional: true })).toBe(true)
            expect(await readRow(email)).toMatchObject({ suppressed: true, deleted: false })
        })

        it('does not undo a removal that a lagging read missed', async () => {
            const email = `removed-${team.id}@example.com`
            await bounceForAnotherTeam(email)
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                `INSERT INTO posthog_messagesuppression
                    (id, team_id, identifier, source, reason, transient_bounce_count,
                     suppressed, suppressed_at, deleted, created_at, updated_at)
                 VALUES (gen_random_uuid(), $1, $2, 'BOUNCE', NULL, 0, false, NULL, true, NOW(), NOW())`,
                [team.id, email],
                'test-insert-removed-suppression'
            )

            await (newService(true) as any).upsertHardBounces(team.id, [email], 'copied', { keepRemoved: true })

            expect(await readRow(email)).toMatchObject({ suppressed: false, deleted: true })
        })
    })

    describe('cache invalidation', () => {
        it("a write for one team does not evict another team's cached entries", async () => {
            // Guards against a regression from markForRefresh(touchedKeys) back to clear() — clear()
            // would drop every team's cache on any write, causing a thundering-herd read against
            // Postgres in busy multi-tenant pods.
            const svc = new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv())
            const otherTeamId = await createTeam(hub.postgres, team.organization_id)
            const otherEmail = 'keep-me-cached@example.com'
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                `INSERT INTO posthog_messagesuppression
                    (id, team_id, identifier, source, reason, transient_bounce_count,
                     suppressed, suppressed_at, deleted, created_at, updated_at)
                 VALUES (gen_random_uuid(), $1, $2, 'BOUNCE', 'test row', 5,
                     true, NOW(), false, NOW(), NOW())`,
                [otherTeamId, otherEmail],
                'test-insert-other-team'
            )

            // Warm both teams' caches.
            expect(await svc.isSuppressed(otherTeamId, otherEmail)).toBe(true)

            // Simulate a state change we should NOT observe via cache (would only be visible via a
            // full cache clear + refetch): delete the row directly.
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                `DELETE FROM posthog_messagesuppression WHERE team_id = $1 AND identifier = $2`,
                [otherTeamId, otherEmail],
                'test-delete-other-team'
            )

            // Trigger a write to `team.id` — must not invalidate other-team entries.
            await svc.recordTransientBounces(team.id, ['unrelated@example.com'], 'temp')

            // Other team's entry is still served from cache (would be `false` if clear() ran).
            expect(await svc.isSuppressed(otherTeamId, otherEmail)).toBe(true)
        })
    })

    describe('isSuppressed', () => {
        it.each([
            ['a bounce blocks marketing email', 'BOUNCE', 'test row', false, true],
            ['a soft-bounce suppression lets transactional email through', 'BOUNCE', 'test row', true, false],
            [
                'a hard bounce from before hard_bounced_at blocks transactional email',
                'BOUNCE',
                'Auto-suppressed after a hard bounce',
                true,
                true,
            ],
            ['a manual entry blocks marketing email', 'MANUAL', 'test row', false, true],
            ['a manual entry lets transactional email through', 'MANUAL', 'test row', true, false],
            [
                'an imported Customer.io invalid address blocks transactional email',
                'BOUNCE',
                'Imported from Customer.io (invalid address)',
                true,
                true,
            ],
            ['a complaint blocks marketing email', 'COMPLAINT', 'test row', false, true],
            ['a complaint lets transactional email through', 'COMPLAINT', 'test row', true, false],
            ['an address that is not on the list is not blocked', null, null, false, false],
        ] as const)('%s', async (_label, source, reason, transactional, expected) => {
            const svc = new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv())
            const email = 'listed@example.com'
            if (source) {
                await hub.postgres.query(
                    PostgresUse.COMMON_WRITE,
                    `INSERT INTO posthog_messagesuppression
                        (id, team_id, identifier, source, reason, transient_bounce_count,
                         suppressed, suppressed_at, deleted, created_at, updated_at)
                     VALUES (gen_random_uuid(), $1, $2, $3, $4, 0,
                         true, NOW(), false, NOW(), NOW())`,
                    [team.id, email, source, reason],
                    'test-insert-suppression'
                )
            }

            expect(await svc.isSuppressed(team.id, email, { transactional })).toBe(expected)
        })

        // A load that throws holds every send in the batch, so a bad key must not break a valid team's lookup.
        it.each<[string, unknown, string]>([
            ...INVALID_TEAM_ID_KEYS.map((key): [string, unknown, string] => [
                `invalid team id ${String(key)}`,
                key,
                'listed@example.com',
            ]),
            ['an address with a NUL byte', null, 'a\u0000b@example.com'],
        ])('keeps an address suppressed when %s shares its load', async (_case, badTeamId, badEmail) => {
            const svc = new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv())
            const email = 'listed@example.com'
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                `INSERT INTO posthog_messagesuppression
                    (id, team_id, identifier, source, reason, transient_bounce_count,
                     suppressed, suppressed_at, deleted, created_at, updated_at)
                 VALUES (gen_random_uuid(), $1, $2, 'BOUNCE', 'test row', 5,
                     true, NOW(), false, NOW(), NOW())`,
                [team.id, email],
                'test-insert-suppression'
            )

            const results = await Promise.all([
                svc.isSuppressed(team.id, email),
                svc.isSuppressed((badTeamId ?? team.id) as number, badEmail),
            ])

            expect(results).toEqual([true, false])
        })
    })

    describe('write failures', () => {
        type WriteCall = (svc: EmailSuppressionService, throwOnFailure?: boolean) => Promise<void>
        const writes: [string, WriteCall][] = [
            [
                'recordTransientBounces',
                (svc, t) =>
                    svc.recordTransientBounces(team.id, ['a@example.com'], undefined, undefined, { throwOnFailure: t }),
            ],
            [
                'recordHardBounces',
                (svc, t) => svc.recordHardBounces(team.id, ['a@example.com'], undefined, { throwOnFailure: t }),
            ],
            [
                'recordGlobalHardBounces',
                (svc, t) => svc.recordGlobalHardBounces(['a@example.com'], undefined, { throwOnFailure: t }),
            ],
            [
                'recordComplaints',
                (svc, t) => svc.recordComplaints(team.id, ['a@example.com'], undefined, { throwOnFailure: t }),
            ],
            [
                'recordDeliveries',
                (svc, t) =>
                    svc.recordDeliveries(team.id, ['a@example.com'], '2024-01-01T00:00:00Z', { throwOnFailure: t }),
            ],
            [
                'recordDeliveries clearing the global list',
                (svc, t) =>
                    svc.recordDeliveries(team.id, ['a@example.com'], '2024-01-01T00:00:00Z', {
                        clearGlobal: true,
                        throwOnFailure: t,
                    }),
            ],
        ]

        it.each(writes)('%s rejects on a failed write only when asked to', async (_name, write) => {
            const svc = new EmailSuppressionService(hub.postgres, {
                ...emailSuppressionConfigFromEnv(),
                writeRetry: { budgetMs: 0, initialDelayMs: 0 },
            })
            await hub.postgres.end()

            await expect(write(svc)).resolves.toBeUndefined()
            await expect(write(svc, true)).rejects.toThrow()
        })

        it('recordDeliveries rejects when only the global clear fails, when asked to', async () => {
            const email = `held-global-${team.id}@example.com`
            const config = emailSuppressionConfigFromEnv()
            await new EmailSuppressionService(hub.postgres, config).recordGlobalHardBounces(
                [email],
                new Date(Date.now() - 120_000).toISOString()
            )
            const impatientUrl = new URL(hub.DATABASE_URL)
            impatientUrl.searchParams.set('options', '-c lock_timeout=100')
            const impatient = new PostgresRouter({
                DATABASE_URL: impatientUrl.toString(),
                POSTGRES_CONNECTION_POOL_SIZE: 1,
            })
            const holder = new Client({ connectionString: hub.DATABASE_URL })
            await holder.connect()
            try {
                await holder.query('BEGIN')
                await holder.query('SELECT email FROM posthog_emailhardbounce WHERE email = $1 FOR UPDATE', [email])

                await expect(
                    new EmailSuppressionService(impatient, config).recordDeliveries(
                        team.id,
                        [email],
                        new Date().toISOString(),
                        { clearGlobal: true, throwOnFailure: true }
                    )
                ).rejects.toThrow('lock timeout')
            } finally {
                await holder.end()
                await impatient.end()
            }
            const enforcing = new EmailSuppressionService(hub.postgres, { ...config, globalHardBounceEnforce: true })
            expect(await enforcing.isSuppressed(team.id, email)).toBe(true)
        })
    })

    describe('a write the database refuses', () => {
        const OPERATIONS = [
            'transient_bounce',
            'hard_bounce',
            'global_hard_bounce',
            'complaint',
            'delivery_reset',
            'global_hard_bounce_clear',
            'global_hard_bounce_copy',
            'global_hard_bounce_release',
        ]

        type Write = (
            svc: EmailSuppressionService,
            email: string,
            options?: SuppressionWriteOptions
        ) => Promise<unknown>

        const droppedWrites = async (registry: Registry = register): Promise<Record<string, number>> => {
            const metric = await registry.getSingleMetric('cdp_email_suppression_dropped_writes_total')?.get()
            return Object.fromEntries((metric?.values ?? []).map((v) => [String(v.labels.operation), v.value]))
        }

        const enforcing = (postgres: Pick<PostgresRouter, 'query'>): EmailSuppressionService =>
            new EmailSuppressionService(postgres, { ...emailSuppressionConfigFromEnv(), globalHardBounceEnforce: true })

        const bounceForAnotherTeam = async (email: string): Promise<void> => {
            const otherTeamId = await createTeam(hub.postgres, team.organization_id)
            await enforcing(hub.postgres).recordHardBounces(otherTeamId, [email], 'smtp; 550 5.1.1 user unknown')
            await enforcing(hub.postgres).recordGlobalHardBounces([email])
        }

        const copyThenLapse = async (email: string): Promise<void> => {
            await bounceForAnotherTeam(email)
            await enforcing(hub.postgres).isSuppressed(team.id, email)
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                `UPDATE posthog_emailhardbounce
                 SET first_bounced_at = NOW() - INTERVAL '3 days', last_bounced_at = NOW() - INTERVAL '2 days'
                 WHERE email = $1`,
                [email],
                'test-lapse-global-hard-bounce'
            )
        }

        const countedWhileLocked = async (
            table: string,
            write: (svc: EmailSuppressionService) => Promise<unknown>
        ): Promise<Record<string, number>> => {
            const impatientUrl = new URL(hub.DATABASE_URL)
            impatientUrl.searchParams.set('options', '-c lock_timeout=100')
            const impatient = new PostgresRouter({
                DATABASE_URL: impatientUrl.toString(),
                POSTGRES_CONNECTION_POOL_SIZE: 1,
            })
            const holder = new Client({ connectionString: hub.DATABASE_URL })
            await holder.connect()
            const before = await droppedWrites()
            try {
                await holder.query('BEGIN')
                await holder.query(`LOCK TABLE ${table} IN EXCLUSIVE MODE`)

                await write(enforcing(impatient))
            } finally {
                await holder.end()
                await impatient.end()
            }
            const after = await droppedWrites()
            return Object.fromEntries(
                Object.entries(after)
                    .map(([label, value]) => [label, value - (before[label] ?? 0)])
                    .filter(([, delta]) => delta !== 0)
            )
        }

        const TEAM_LIST = 'posthog_messagesuppression'
        const GLOBAL_LIST = 'posthog_emailhardbounce'

        const REFUSED_WRITES: [string, string, ((email: string) => Promise<void>) | null, Write][] = [
            [
                'transient_bounce',
                TEAM_LIST,
                null,
                (svc, email, options) => svc.recordTransientBounces(team.id, [email], undefined, undefined, options),
            ],
            [
                'hard_bounce',
                TEAM_LIST,
                null,
                (svc, email, options) => svc.recordHardBounces(team.id, [email], undefined, options),
            ],
            [
                'global_hard_bounce',
                GLOBAL_LIST,
                null,
                (svc, email, options) => svc.recordGlobalHardBounces([email], undefined, options),
            ],
            [
                'complaint',
                TEAM_LIST,
                null,
                (svc, email, options) => svc.recordComplaints(team.id, [email], undefined, options),
            ],
            [
                'delivery_reset',
                TEAM_LIST,
                null,
                (svc, email, options) => svc.recordDeliveries(team.id, [email], new Date().toISOString(), options),
            ],
            [
                'global_hard_bounce_clear',
                GLOBAL_LIST,
                bounceForAnotherTeam,
                (svc, email, options) =>
                    svc.recordDeliveries(team.id, [email], new Date().toISOString(), { clearGlobal: true, ...options }),
            ],
            [
                'global_hard_bounce_copy',
                TEAM_LIST,
                bounceForAnotherTeam,
                (svc, email) => svc.isSuppressed(team.id, email),
            ],
            ['global_hard_bounce_release', TEAM_LIST, copyThenLapse, (svc, email) => svc.isSuppressed(team.id, email)],
        ]

        describe('a dropped connection', () => {
            // Each dropped connection moves the clock one second, so the 15-second budget runs out without real time.
            let now = 0
            beforeEach(() => {
                now = 1_000_000
                jest.spyOn(performance, 'now').mockImplementation(() => now)
            })
            afterEach(() => {
                jest.restoreAllMocks()
            })

            const dropped = (): Promise<never> => {
                now += 1_000
                return Promise.reject(new DependencyUnavailableError('ECONNRESET', 'Postgres', new Error('ECONNRESET')))
            }

            // Fails the next `failures` queries the way PostgresRouter reports a dropped connection.
            type DroppingPostgres = { postgres: Pick<PostgresRouter, 'query'>; failures: number }
            const dropping = (): DroppingPostgres => {
                const fake: DroppingPostgres = {
                    failures: 0,
                    postgres: { query: (...args) => (fake.failures-- > 0 ? dropped() : hub.postgres.query(...args)) },
                }
                return fake
            }

            const service = (fake: DroppingPostgres): EmailSuppressionService =>
                new EmailSuppressionService(fake.postgres, {
                    ...emailSuppressionConfigFromEnv(),
                    writeRetry: { budgetMs: 15_000, initialDelayMs: 0 },
                })

            const stored = async (table: string, email: string): Promise<boolean> => {
                const column = table === GLOBAL_LIST ? 'email' : 'identifier'
                const result = await hub.postgres.query(
                    PostgresUse.COMMON_READ,
                    `SELECT 1 FROM ${table} WHERE ${column} = $1`,
                    [email],
                    'test-read-stored-write'
                )
                return result.rows.length > 0
            }

            const email = (name: string): string => `${name}-${team.id}@example.com`

            it.each(REFUSED_WRITES.slice(0, 4))('retries a %s write', async (operation, table, _setup, write) => {
                const fake = dropping()
                fake.failures = 2

                await write(service(fake), email(`retried-${operation}`))

                expect(await stored(table, email(`retried-${operation}`))).toBe(true)
            })

            it.each(REFUSED_WRITES.slice(0, 4))(
                'leaves the retry of a %s write to a caller that takes the error',
                async (operation, table, _setup, write) => {
                    const fake = dropping()
                    fake.failures = 1

                    await expect(
                        write(service(fake), email(`rethrown-${operation}`), { throwOnFailure: true })
                    ).rejects.toThrow('ECONNRESET')

                    expect(await stored(table, email(`rethrown-${operation}`))).toBe(false)
                }
            )

            const landedAfterDelivery: [string, string, (email: string) => Promise<boolean>][] = [
                ['delivery_reset', TEAM_LIST, async (email) => (await readRow(email))?.transient_bounce_count === 0],
                [
                    'global_hard_bounce_clear',
                    GLOBAL_LIST,
                    async (email) =>
                        (
                            await hub.postgres.query(
                                PostgresUse.COMMON_READ,
                                `SELECT last_delivered_at IS NOT NULL AS cleared FROM ${GLOBAL_LIST} WHERE email = $1`,
                                [email],
                                'test-read-global-clear'
                            )
                        ).rows[0]?.cleared,
                ],
            ]

            it.each(landedAfterDelivery)('retries a %s write', async (operation, droppedTable, landed) => {
                const address = email(`delivered-${operation}`)
                await bounceForAnotherTeam(address)
                await enforcing(hub.postgres).recordTransientBounces(team.id, [address], 'temp')
                let droppedOnce = false
                const svc = service({
                    failures: 0,
                    postgres: {
                        query: (...args) =>
                            !droppedOnce && String(args[1]).includes(`UPDATE ${droppedTable}`)
                                ? ((droppedOnce = true), dropped())
                                : hub.postgres.query(...args),
                    },
                })
                const before = await droppedWrites()

                await svc.recordDeliveries(team.id, [address], new Date(Date.now() + 60_000).toISOString(), {
                    clearGlobal: true,
                })

                expect(droppedOnce).toBe(true)
                expect(await landed(address)).toBe(true)
                expect((await droppedWrites())[operation]).toBe(before[operation])
            })

            // Sleeps move the controlled clock too, so a retry's wait counts toward the window.
            const slowRetries = (query: PostgresRouter['query']): EmailSuppressionService => {
                jest.spyOn(global, 'setTimeout').mockImplementation(((resolve: () => void, ms: number) => {
                    now += ms
                    resolve()
                }) as unknown as typeof setTimeout)
                return new EmailSuppressionService(
                    { query },
                    { ...emailSuppressionConfigFromEnv(), writeRetry: { budgetMs: 15_000, initialDelayMs: 1_000 } }
                )
            }
            const landed = (): Promise<never> => Promise.resolve({ rows: [], rowCount: 1 }) as Promise<never>

            it('gives up within the budget and one try when each try fails just inside the budget', async () => {
                const svc = slowRetries(() => {
                    now += 13_000
                    return dropped()
                })
                const started = now

                await svc.recordHardBounces(team.id, [email('slow-tries')])

                expect(now - started).toBeLessThanOrEqual(15_000 + 14_000)
            })

            it('keeps a write inside the window of its first failure when a later write opens a new one', async () => {
                let releaseFirst: () => void = () => {}
                const firstHeld = new Promise<void>((resolve) => (releaseFirst = resolve))
                let firstTries = 0
                let laterTries = 0
                const svc = slowRetries(((...args: Parameters<PostgresRouter['query']>) => {
                    if (!(args[2] as unknown[]).includes(email('first-window'))) {
                        return ++laterTries === 1 ? dropped() : landed()
                    }
                    firstTries++
                    return firstTries === 1 ? dropped() : firstTries === 2 ? firstHeld.then(dropped) : landed()
                }) as PostgresRouter['query'])

                const firstWrite = svc.recordHardBounces(team.id, [email('first-window')])
                await new Promise((resolve) => setImmediate(resolve))
                now += 15_000
                await svc.recordHardBounces(team.id, [email('later-window')])
                releaseFirst()
                await firstWrite

                expect(firstTries).toBe(2)
            })

            it('keeps a slow first try to its own budget when another write opens a window meanwhile', async () => {
                let releaseFirst: () => void = () => {}
                const firstHeld = new Promise<void>((resolve) => (releaseFirst = resolve))
                let firstTries = 0
                let laterTries = 0
                const svc = slowRetries(((...args: Parameters<PostgresRouter['query']>) => {
                    if (!(args[2] as unknown[]).includes(email('slow-first'))) {
                        return laterTries++ === 0 ? dropped() : new Promise<never>(() => {})
                    }
                    return ++firstTries === 1 ? firstHeld.then(dropped) : dropped()
                }) as PostgresRouter['query'])
                const started = now

                const firstWrite = svc.recordHardBounces(team.id, [email('slow-first')])
                await new Promise((resolve) => setImmediate(resolve))
                now += 7_000
                void svc.recordHardBounces(team.id, [email('opens-window')])
                await new Promise((resolve) => setImmediate(resolve))
                now += 1_000
                releaseFirst()
                await firstWrite

                expect(now - started).toBeLessThanOrEqual(15_000 + 1_000)
            })

            it('opens a fresh window for writes after a slow first try fails past its budget', async () => {
                let releaseSlow: () => void = () => {}
                const slowHeld = new Promise<void>((resolve) => (releaseSlow = resolve))
                let freshTries = 0
                const svc = slowRetries(((...args: Parameters<PostgresRouter['query']>) => {
                    if ((args[2] as unknown[]).includes(email('slow-past-budget'))) {
                        return slowHeld.then(dropped)
                    }
                    return ++freshTries === 1 ? dropped() : landed()
                }) as PostgresRouter['query'])

                const slowWrite = svc.recordHardBounces(team.id, [email('slow-past-budget')])
                await new Promise((resolve) => setImmediate(resolve))
                now += 20_000
                releaseSlow()
                await slowWrite
                await svc.recordHardBounces(team.id, [email('fresh')])

                expect(freshTries).toBe(2)
            })

            const spentByDelivery: [string, string, boolean][] = [
                ['bounce count reset', TEAM_LIST, false],
                ['global hard bounce clear', GLOBAL_LIST, true],
            ]

            it.each(spentByDelivery)(
                'keeps the retry window of bounces and complaints when a %s spent the delivery window',
                async (_write, spendingTable, clearGlobal) => {
                    let complaintTries = 0
                    let delivering = true
                    const svc = slowRetries(((...args: Parameters<PostgresRouter['query']>) => {
                        if (delivering) {
                            return String(args[1]).includes(`UPDATE ${spendingTable}`) ? dropped() : landed()
                        }
                        if (++complaintTries === 1) {
                            return dropped()
                        }
                        // The landing try reaches Postgres, whose pool needs the real timers back.
                        jest.mocked(global.setTimeout).mockRestore()
                        return hub.postgres.query(...args)
                    }) as PostgresRouter['query'])
                    const before = await droppedWrites()

                    await svc.recordDeliveries(team.id, [email('spent')], new Date().toISOString(), { clearGlobal })
                    delivering = false
                    await svc.recordComplaints(team.id, [email(`complained-after-${spendingTable}`)])

                    expect(await stored(TEAM_LIST, email(`complained-after-${spendingTable}`))).toBe(true)
                    expect(await droppedWrites()).toEqual({
                        ...before,
                        [clearGlobal ? 'global_hard_bounce_clear' : 'delivery_reset']:
                            before[clearGlobal ? 'global_hard_bounce_clear' : 'delivery_reset'] + 1,
                    })
                }
            )

            it('starts no new outage when a try hangs past the budget', async () => {
                let afterHangTries = 0
                const svc = slowRetries(((...args: Parameters<PostgresRouter['query']>) => {
                    const emails = args[2] as unknown[]
                    if (emails.includes(email('hangs'))) {
                        now += 16_000
                    } else if (emails.includes(email('after-hang')) && ++afterHangTries > 1) {
                        jest.mocked(global.setTimeout).mockRestore()
                        return hub.postgres.query(...args)
                    }
                    return dropped()
                }) as PostgresRouter['query'])

                await svc.recordHardBounces(team.id, [email('spends-window')])
                await svc.recordHardBounces(team.id, [email('hangs')])
                await svc.recordHardBounces(team.id, [email('after-hang')])
                jest.restoreAllMocks()

                expect(await stored(TEAM_LIST, email('after-hang'))).toBe(false)
            })

            it('holds the consumer for at most one budget per kind of write in one outage', async () => {
                const svc = slowRetries(dropped as PostgresRouter['query'])
                const started = now

                await svc.recordDeliveries(team.id, [email('alternating')], new Date().toISOString())
                await svc.recordComplaints(team.id, [email('alternating')])
                await svc.recordDeliveries(team.id, [email('alternating')], new Date().toISOString())
                await svc.recordComplaints(team.id, [email('alternating')])

                expect(now - started).toBeLessThanOrEqual(2 * 15_000 + 6 * 1_000)
            })

            it('gives each write one try once the outage window ends, until Postgres stays quiet for the budget', async () => {
                const fake = dropping()
                const svc = service(fake)

                fake.failures = Infinity
                await svc.recordHardBounces(team.id, [email('exhausted')])
                fake.failures = 0
                await svc.recordHardBounces(team.id, [email('lands')])
                fake.failures = 1
                await svc.recordHardBounces(team.id, [email('one-try')])
                now += 15_000
                fake.failures = 1
                await svc.recordHardBounces(team.id, [email('next-outage')])

                const outcomes = await Promise.all(
                    ['exhausted', 'lands', 'one-try', 'next-outage'].map((name) => stored(TEAM_LIST, email(name)))
                )
                expect(outcomes).toEqual([false, true, false, true])
            })
        })

        it('exports every operation at zero when the service loads', async () => {
            let registry: Registry | undefined
            jest.isolateModules(() => {
                registry = require('prom-client').register
                require('./email-suppression.service')
            })

            expect(await droppedWrites(registry)).toEqual(Object.fromEntries(OPERATIONS.map((op) => [op, 0])))
        })

        it.each(REFUSED_WRITES)(
            'counts a dropped %s write and still returns',
            async (operation, lockedTable, setup, write) => {
                const email = `refused-${operation}-${team.id}@example.com`
                await setup?.(email)

                expect(await countedWhileLocked(lockedTable, (svc) => write(svc, email))).toEqual({ [operation]: 1 })
            }
        )

        it.each(REFUSED_WRITES.slice(0, 6))(
            'leaves a %s write the caller sees fail uncounted',
            async (operation, lockedTable, setup, write) => {
                const email = `rethrown-${operation}-${team.id}@example.com`
                await setup?.(email)

                const moved = await countedWhileLocked(lockedTable, (svc) =>
                    expect(write(svc, email, { throwOnFailure: true })).rejects.toThrow()
                )

                expect(moved).toEqual({})
            }
        )
    })
})
