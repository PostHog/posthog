import { firstLookupGoesWhereNothingListens, lookupAnswers, stopAnsweringLookups } from '~/tests/helpers/mocks/dns.mock'
import { createMockJobQueue } from '~/tests/helpers/mocks/job-queue.mock'
import { mockFetch } from '~/tests/helpers/mocks/request.mock'

import { DateTime } from 'luxon'
import { KafkaConsumer, Message, Metadata, TopicPartitionOffset } from 'node-rdkafka'
import { randomUUID } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { createServer, request as httpRequest } from 'node:http'
import { AddressInfo } from 'node:net'
import { join } from 'node:path'
import { Pool, QueryConfig } from 'pg'
import { register } from 'prom-client'
import supertest from 'supertest'
import { v5 as uuidv5 } from 'uuid'

import { VMState } from '@posthog/hogvm'

import { FixtureHogFlowBuilder } from '~/cdp/_tests/builders/hogflow.builder'
import {
    BucketProxy,
    DeliveredEmail,
    ENDPOINT_THAT_REFUSES_CONNECTIONS,
    StoredFile,
    attachmentFile,
    deliveredTo,
    sesTransportFor,
    uploadAttachment,
} from '~/cdp/_tests/email-delivery-fakes'
import { FakePostHog, startFakePostHog } from '~/cdp/_tests/fake-posthog'
import { FakeSes, FakeSesAttachment, FakeSesFault, FakeSesMessage, startFakeSes } from '~/cdp/_tests/fake-ses'
import { createExampleInvocation, insertIntegration } from '~/cdp/_tests/fixtures'
import { postgresThatDropsConnections } from '~/cdp/_tests/postgres-that-drops-connections'
import { CdpApi } from '~/cdp/cdp-api'
import { getDefaultCdpConfig } from '~/cdp/config'
import { EMAIL_STATUS_OUTPUT } from '~/cdp/outputs/outputs'
import {
    CdpProducerName,
    MSK_CDP_INTAKE_PRODUCER,
    WAREHOUSE_PRODUCER,
    WARPSTREAM_CYCLOTRON_PRODUCER,
    WARPSTREAM_INGESTION_PRODUCER,
} from '~/cdp/outputs/producers'
import { createCdpOutputsRegistry } from '~/cdp/outputs/registry'
import {
    CyclotronInvocationQueueParametersEmailSchema,
    CyclotronInvocationQueueParametersEmailType,
} from '~/cdp/schema/cyclotron'
import { v2JobToInvocation } from '~/cdp/services/cyclotron-v2/job-codec'
import { CyclotronV2DequeuedJob } from '~/cdp/services/cyclotron-v2/types'
import { TRANSACTIONAL_EMAIL_EVENT } from '~/cdp/services/hogflows/hogflow-sensitivity'
import { CyclotronJobInvocationHogFunction, CyclotronJobInvocationResult } from '~/cdp/types'
import { setupExpressApp } from '~/common/api/router'
import { KAFKA_EMAIL_STATUS } from '~/common/config/kafka-topics'
import { KafkaProducerWrapper } from '~/common/kafka/producer'
import { APP_METRICS_OUTPUT, LOG_ENTRIES_OUTPUT, MESSAGE_ASSETS_OUTPUT } from '~/common/outputs'
import { KafkaProducerRegistry } from '~/common/outputs/kafka-producer-registry'
import { RedisV2, createRedisV2PoolFromConfig } from '~/common/redis/redis-v2'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { PostgresRouter, PostgresUse } from '~/common/utils/db/postgres'
import { parseJSON } from '~/common/utils/json-parse'
import { UUIDT } from '~/common/utils/utils'
import { createCdpConsumerDeps } from '~/tests/helpers/cdp'
import { waitForExpect } from '~/tests/helpers/expectations'
import { FakeSes as TrackingFakeSes } from '~/tests/helpers/fake-ses'
import { ensureKafkaTopics } from '~/tests/helpers/kafka'
import { pinDate } from '~/tests/helpers/pin-date'
import { createRecordingIngestionOutputs } from '~/tests/helpers/recording-ingestion-outputs'
import { createTestTeamFixture } from '~/tests/helpers/sql'
import { INVALID_TEAM_ID_KEYS } from '~/tests/helpers/team'

import { Hub, Team } from '../../../types'
import { SesBucket } from '../job-queue/job-queue-rate-limited-postgres-v2'
import { RecipientsManagerService } from '../managers/recipients-manager.service'
import { TeamWorkflowsConfigService } from '../managers/team-workflows-config.service'
import { HogFunctionMonitoringService } from '../monitoring/hog-function-monitoring.service'
import { MAX_PENDING_EMAIL_REPORTS, WorkflowsActivationReporter } from '../monitoring/workflows-activation-reporter'
import { RateLimiterService } from '../rate-limiter/rate-limiter.service'
import { AttachmentStore } from './attachment-store'
import { selectEmailSenderIntegrationId } from './email-sender-selection'
import { EmailStatus, EmailStatusService } from './email-status.service'
import { EmailSuppressionService, emailSuppressionConfigFromEnv } from './email-suppression.service'
import {
    EmailService,
    EmailServiceConfig,
    formatMailbox,
    parseAddressList,
    parseTierCaps,
    sanitizeEmailSubject,
    teamEmailCapBucket,
} from './email.service'
import { MailDevAPI, mailDevWebUrl } from './helpers/maildev'
import { SesWebhookHandler } from './helpers/ses'
import { SesDeliveryNotice, parseSesDeliveryNotice } from './helpers/ses-delivery-notice'
import { SesEventRecord } from './helpers/ses-events'
import { EmailTrackingCodeSigner, MESSAGE_CREATED_HEADER_NAME } from './helpers/tracking-code'
import { InFlightRegistry } from './in-flight-registry'
import { MessageAssetsService } from './message-assets.service'
import { MessageDelivery } from './message-delivery'
import { MESSAGE_MAX_BYTES, estimateMessageBytes } from './message-estimate'
import { deliveryKeyOf } from './message-id'
import { RecipientTokensService } from './recipient-tokens.service'

async function metricValue(name: string, labels: Record<string, string | number>, metricName = name): Promise<number> {
    const metric = await register.getSingleMetric(name)!.get()
    const values: { labels: Partial<Record<string, string | number>>; value: number; metricName?: string }[] =
        metric.values
    const sample = values.find(
        (value) =>
            (value.metricName ?? name) === metricName &&
            Object.entries(labels).every(([key, labelValue]) => value.labels[key] === labelValue)
    )
    return sample?.value ?? 0
}

async function metricTotal(name: string, labels: Record<string, string>, metricName: string): Promise<number> {
    const metric = await register.getSingleMetric(name)!.get()
    const values: { labels: Partial<Record<string, string | number>>; value: number; metricName?: string }[] =
        metric.values
    return values
        .filter(
            (value) =>
                value.metricName === metricName &&
                Object.entries(labels).every(([key, labelValue]) => value.labels[key] === labelValue)
        )
        .reduce((total, value) => total + value.value, 0)
}

describe('sanitizeEmailSubject', () => {
    it.each([
        ['passes through normal text', 'Hello World', 'Hello World'],
        ['strips null bytes', 'Hello\x00World', 'HelloWorld'],
        ['replaces newlines with space', 'Hello\r\nWorld', 'Hello World'],
        ['replaces lone CR with space', 'Hello\rWorld', 'Hello World'],
        ['replaces lone LF with space', 'Hello\nWorld', 'Hello World'],
        ['strips control chars (BEL, BS, ESC)', 'He\x07ll\x08o\x1BWorld', 'HelloWorld'],
        ['strips DEL character', 'Hello\x7FWorld', 'HelloWorld'],
        ['preserves horizontal tab', 'Hello\tWorld', 'Hello\tWorld'],
        ['trims leading/trailing whitespace', '  Hello World  ', 'Hello World'],
        [
            'collapses multiple newlines into single space',
            'Hello \\ \ goodbye rn\r\n\r\nn ¯\_(ツ)_/¯',
            'Hello \\  goodbye rn n ¯\_(ツ)_/¯',
        ],
        ['handles mixed control chars and newlines', '\x00Hello\r\n\x07World\x1B', 'Hello World'],
        ['preserves unicode characters', 'Héllo Wörld 🎉', 'Héllo Wörld 🎉'],
        ['preserves email-typical special chars', 'Re: Your order #1234 — 50% off!', 'Re: Your order #1234 — 50% off!'],
    ])('%s', (_name, input, expected) => {
        expect(sanitizeEmailSubject(input)).toEqual(expected)
    })
})

describe('formatMailbox', () => {
    it.each([
        ['no name', undefined, 'a@example.com'],
        ['an empty name', '  ', 'a@example.com'],
        ['a plain name', 'Dry Run', '"Dry Run" <a@example.com>'],
        ['an apostrophe and ampersand', "O'Brien & Co", `"O'Brien & Co" <a@example.com>`],
        ['a double quote', 'The "Real" Dry', '"The \\"Real\\" Dry" <a@example.com>'],
        ['a backslash', 'Dry\\Run', '"Dry\\\\Run" <a@example.com>'],
        [
            'a line break that would start a header',
            'Dry\r\nBcc: x@example.com',
            '"DryBcc: x@example.com" <a@example.com>',
        ],
        [
            'a non-ASCII name as an RFC 2047 encoded word',
            'Café Müller',
            '=?UTF-8?Q?Caf=C3=A9_M=C3=BCller?= <a@example.com>',
        ],
    ])('formats %s', (_name, name, expected) => {
        expect(formatMailbox(name, 'a@example.com')).toEqual(expected)
    })

    it.each([
        ['CJK name with a character outside the emoji range', '株式会社山田商事部𠮷田'.repeat(4)],
        ['emoji name', 'Launch party 🎉🚀 '.repeat(5)],
    ])('keeps a long %s intact across encoded words', (_desc, name) => {
        const [displayName, address] = formatMailbox(name, 'a@example.com').split(' <')
        const encodedWords = displayName.split(' ')

        expect(encodedWords.map(decodeEncodedWord).join('')).toEqual(name.trim())
        expect(address).toEqual('a@example.com>')
        expect(encodedWords.length).toBeGreaterThan(1)
        expect(Math.max(...encodedWords.map((word) => word.length))).toBeLessThanOrEqual(75)
    })
})

function decodeEncodedWord(word: string): string {
    const [, encoding, text] = word.match(/^=\?UTF-8\?([BQ])\?(.*)\?=$/i)!
    const bytes =
        encoding.toUpperCase() === 'B'
            ? Buffer.from(text, 'base64')
            : Buffer.from(
                  text
                      .replace(/_/g, ' ')
                      .replace(/=([0-9A-F]{2})/gi, (_, hex) => String.fromCharCode(parseInt(hex, 16))),
                  'latin1'
              )
    return bytes.toString('utf8')
}

describe('parseAddressList', () => {
    it.each([
        ['clean input', 'a@b.com, c@d.com', ['a@b.com', 'c@d.com']],
        ['extra spaces', '  a@b.com ,  c@d.com  ', ['a@b.com', 'c@d.com']],
        ['trailing comma', 'a@b.com, c@d.com,', ['a@b.com', 'c@d.com']],
    ])('%s', (_name, input, expected) => {
        expect(parseAddressList(input)).toEqual(expected)
    })

    it('should return undefined for empty values', () => {
        expect(parseAddressList(undefined)).toBeUndefined()
        expect(parseAddressList('')).toBeUndefined()
        expect(parseAddressList(',')).toBeUndefined()
    })
})

let integrationIdBase: number

const getIntegrationId = (id: number): number => integrationIdBase + id

const createEmailParams = (
    params: Partial<CyclotronInvocationQueueParametersEmailType> = {}
): CyclotronInvocationQueueParametersEmailType => {
    const from = params.from ?? { integrationId: 1 }
    return {
        type: 'email',
        to: { email: 'test@example.com', name: 'Test User' },
        subject: 'Test Subject',
        text: 'Test Text',
        html: 'Test HTML',
        ...params,
        from: {
            ...from,
            integrationId: getIntegrationId(from.integrationId),
            integrationIds: from.integrationIds?.map(getIntegrationId),
        },
    }
}
const emailSeriesCounts = async (): Promise<Record<string, number>> =>
    Object.fromEntries(
        ((await register.getSingleMetric('cdp_hog_function_metric')?.get())?.values ?? [])
            .filter(({ labels }) => labels.metric_kind === 'email')
            .map(({ labels, value }) => [String(labels.metric_name), value])
    )
const emailSeriesCountedFor = async (result: CyclotronJobInvocationResult): Promise<Record<string, number>> => {
    const before = await emailSeriesCounts()
    new HogFunctionMonitoringService(
        createRecordingIngestionOutputs([APP_METRICS_OUTPUT, LOG_ENTRIES_OUTPUT]).outputs
    ).queueInvocationResults([result])
    return Object.fromEntries(
        Object.entries(await emailSeriesCounts())
            .map(([name, value]): [string, number] => [name, value - (before[name] ?? 0)])
            .filter(([, delta]) => delta !== 0)
    )
}

describe('EmailService', () => {
    let service: EmailService
    let hub: Hub
    let team: Team
    let workflowsActivationReporter: WorkflowsActivationReporter
    let analytics: FakePostHog
    let ses: FakeSes
    const createService = (
        config: Partial<EmailServiceConfig> = {},
        limiters: {
            workflowEmailRateLimiter?: RateLimiterService
            teamEmailRateLimiter?: RateLimiterService
            sesCopyBucket?: SesBucket
        } = {},
        collaborators: {
            attachmentStore?: AttachmentStore
            teamConfigDb?: PostgresRouter
            emailStatusService?: EmailStatusService
            messageDelivery?: Pick<MessageDelivery, 'deliverOnce'>
        } = {}
    ): EmailService =>
        new EmailService(
            {
                sesAccessKeyId: hub.SES_ACCESS_KEY_ID,
                sesSecretAccessKey: hub.SES_SECRET_ACCESS_KEY,
                sesRegion: hub.SES_REGION,
                sesEndpoint: hub.SES_ENDPOINT,
                sesTrackedConfigurationSet: hub.SES_TRACKED_CONFIGURATION_SET,
                sesUntrackedConfigurationSet: hub.SES_UNTRACKED_CONFIGURATION_SET,
                sesOneAttemptTeams: '*',
                ...config,
            },
            hub.integrationManager,
            new TeamWorkflowsConfigService(collaborators.teamConfigDb ?? hub.postgres, hub.pubSub),
            hub.ENCRYPTION_SALT_KEYS,
            hub.SITE_URL,
            new EmailTrackingCodeSigner(hub.ENCRYPTION_SALT_KEYS, hub.CDP_EMAIL_TRACKING_URL),
            new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv()),
            new RecipientsManagerService(hub.postgres),
            collaborators.emailStatusService ?? null,
            workflowsActivationReporter,
            undefined,
            limiters.workflowEmailRateLimiter ?? null,
            limiters.teamEmailRateLimiter ?? null,
            collaborators.attachmentStore ?? null,
            limiters.sesCopyBucket ?? null,
            collaborators.messageDelivery ?? null
        )
    // The limiter's script reads the time from Redis, which a test cannot freeze. This client answers
    // TIME from Date.now instead, so a test that freezes Date.now also stops the bucket's refill.
    const limiterTimeCall = "redis.call('TIME')"
    const onTestClock = (redis: RedisV2): RedisV2 => ({
        ...redis,
        useClient: (options, callback) =>
            redis.useClient(options, (client) =>
                callback(
                    new Proxy(client, {
                        get: (target, property, receiver) =>
                            property === 'eval'
                                ? (script: string, ...args: [number, ...string[]]) => {
                                      if (!script.includes(limiterTimeCall)) {
                                          throw new Error('The limiter script no longer reads the time from Redis')
                                      }
                                      const nowMs = Date.now()
                                      const time = `{'${Math.floor(nowMs / 1000)}', '${(nowMs % 1000) * 1000}'}`
                                      return target.eval(script.replace(limiterTimeCall, time), ...args)
                                  }
                                : Reflect.get(target, property, receiver),
                    })
                )
            ),
    })
    const limiterValkeyPool = (poolMaxSize: number): RedisV2 =>
        createRedisV2PoolFromConfig({
            connection: hub.CDP_REDIS_HOST
                ? {
                      url: hub.CDP_REDIS_HOST,
                      options: { port: hub.CDP_REDIS_PORT, password: hub.CDP_REDIS_PASSWORD },
                  }
                : { url: hub.REDIS_URL },
            poolMinSize: hub.REDIS_POOL_MIN_SIZE,
            poolMaxSize,
        })
    let limiterRedis: RedisV2 | undefined
    const createRateLimiter = (name: string): RateLimiterService => {
        limiterRedis ??= limiterValkeyPool(hub.REDIS_POOL_MAX_SIZE)
        return new RateLimiterService(onTestClock(limiterRedis), { name })
    }
    const unreachableValkey: RedisV2 = {
        useClient: () => Promise.reject(new Error('connect ECONNREFUSED')),
        usePipeline: () => Promise.reject(new Error('connect ECONNREFUSED')),
    }
    const sendsLeftInTheTeamBudget = async (sender: EmailService): Promise<number> => {
        for (let sent = 0; sent < 3; sent++) {
            const another = createExampleInvocation({ team_id: team.id, id: new UUIDT().toString() })
            another.state.vmState = { stack: [] } as any
            another.queueParameters = createEmailParams({
                from: { integrationId: 1 },
                to: { email: `${randomUUID()}@example.com`, name: 'Another Recipient' },
            })
            if (!(await sender.executeSendEmail(another)).finished) {
                return sent
            }
        }
        throw new Error('the team budget did not run out')
    }
    const activationEvents = () =>
        analytics.events.map(({ event, properties }) => ({
            team: properties.team,
            event,
            properties: Object.fromEntries(
                ['reason', 'channel', 'workflow_id', 'recipient_outside_org']
                    .filter((key) => key in properties)
                    .map((key) => [key, properties[key]])
            ),
        }))
    const settledActivationEvents = async (): Promise<ReturnType<typeof activationEvents>> => {
        await new Promise((resolve) => setImmediate(resolve))
        await analytics.client.flush()
        return activationEvents()
    }
    beforeEach(async () => {
        hub = await createHub({})
        ses = await startFakeSes({
            [hub.SES_TRACKED_CONFIGURATION_SET]: { tracking: true },
            [hub.SES_UNTRACKED_CONFIGURATION_SET]: { tracking: false },
        })
        hub.SES_ENDPOINT = ses.endpoint
        team = (await createTestTeamFixture(hub.postgres)).team
        integrationIdBase = team.id
        await hub.teamManager.getTeam(team.id)
        analytics = await startFakePostHog()
        workflowsActivationReporter = new WorkflowsActivationReporter(hub.teamManager, hub.postgres, analytics.client)
        service = createService()
        mockFetch.mockClear()
    })
    afterEach(async () => {
        jest.useRealTimers()
        await analytics.close()
        await ses.close()
        await closeHub(hub)
    })
    describe('when SES is not configured', () => {
        it('should not crash on construction and should fail explicitly on send', async () => {
            const serviceWithoutSES = new EmailService(
                {
                    sesAccessKeyId: '',
                    sesSecretAccessKey: '',
                    sesRegion: '',
                    sesEndpoint: '',
                    sesTrackedConfigurationSet: 'posthog-messaging',
                    sesUntrackedConfigurationSet: '',
                },
                hub.integrationManager,
                new TeamWorkflowsConfigService(hub.postgres, hub.pubSub),
                hub.ENCRYPTION_SALT_KEYS,
                hub.SITE_URL,
                new EmailTrackingCodeSigner(hub.ENCRYPTION_SALT_KEYS, hub.CDP_EMAIL_TRACKING_URL),
                new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv()),
                new RecipientsManagerService(hub.postgres),
                null,
                workflowsActivationReporter
            )
            await insertIntegration(hub.postgres, team.id, {
                id: getIntegrationId(1),
                kind: 'email',
                config: {
                    email: 'test@posthog.com',
                    name: 'Test User',
                    domain: 'posthog.com',
                    verified: true,
                    provider: 'ses',
                },
            })
            const invocation = createExampleInvocation({ team_id: team.id, id: 'function-1' })
            invocation.id = 'invocation-1'
            invocation.state.vmState = { stack: [] } as any
            invocation.queueParameters = createEmailParams({ from: { integrationId: 1 } })

            const result = await serviceWithoutSES.executeSendEmail(invocation)
            expect(result.error).toBe('SES is not configured - set SES_REGION and AWS credentials')
        })
    })

    describe('executeSendEmail', () => {
        let invocation: CyclotronJobInvocationHogFunction
        beforeEach(async () => {
            await insertIntegration(hub.postgres, team.id, {
                id: getIntegrationId(1),
                kind: 'email',
                config: {
                    email: 'test@posthog.com',
                    name: 'Test User',
                    domain: 'posthog.com',
                    verified: true,
                    provider: 'ses',
                },
            })
            invocation = createExampleInvocation({ team_id: team.id, id: 'function-1' })
            invocation.id = 'invocation-1'
            invocation.state.vmState = {
                stack: [],
            } as any
            invocation.queueParameters = createEmailParams({ from: { integrationId: 1 } })
            invocation.queueMetadata = { originQueue: 'hogflow', originPriority: 2 }
        })
        describe('integration validation', () => {
            beforeEach(async () => {
                await insertIntegration(hub.postgres, team.id, {
                    id: getIntegrationId(2),
                    kind: 'email',
                    config: {
                        email: 'test@other-domain.com',
                        name: 'Test User',
                        domain: 'other-domain.com',
                        verified: false,
                    },
                })
                await insertIntegration(hub.postgres, team.id, {
                    id: getIntegrationId(3),
                    kind: 'slack',
                    config: {},
                })
                await insertIntegration(hub.postgres, team.id, {
                    id: getIntegrationId(5),
                    kind: 'email_sandbox',
                    config: {},
                })
            })
            it.each([
                ['the integration is not found', false, 100],
                ['the integration belongs to another team', true, 1],
            ])(
                'should fail when %s and label it for Prometheus as an unverified sender',
                async (_name, fromOtherTeam, integrationId) => {
                    if (fromOtherTeam) {
                        invocation.teamId = 100
                    }
                    invocation.queueParameters = createEmailParams({
                        from: { integrationId },
                    })
                    const result = await service.executeSendEmail(invocation)
                    expect(result.error).toMatchInlineSnapshot(
                        `"Email integration not found. The sender configured for this step no longer exists — select a new sender in the workflow's email step."`
                    )
                    expect(result.metrics.map(({ metric_name }) => metric_name)).toEqual(['email_failed'])
                    expect(await emailSeriesCountedFor(result)).toEqual({ email_sender_unverified: 1 })
                }
            )
            it.each([
                ['slack', 3],
                ['email_sandbox', 5],
            ])('should validate if the integration is not an email integration (%s)', async (_kind, integrationId) => {
                invocation.queueParameters = createEmailParams({
                    from: { integrationId },
                })
                const result = await service.executeSendEmail(invocation)
                expect(result.error).toMatchInlineSnapshot(
                    `"The integration configured for this step is not an email channel — select an email sender in the workflow's email step."`
                )
            })
            it.each([
                ['a workflow send', true, false, 1],
                ['a workflow test send', true, true, 0],
                ['a hog function send', false, false, 0],
            ])(
                'should fail on an unverified email domain and report it only for a real workflow send: %s',
                async (_name, fromWorkflow, isTest, reports) => {
                    invocation.queueParameters = createEmailParams({
                        from: { integrationId: 2 },
                    })
                    const sentInvocation = fromWorkflow
                        ? { ...invocation, hogFlow: new FixtureHogFlowBuilder().withTeamId(team.id).build() }
                        : invocation
                    const result = await service.executeSendEmail(sentInvocation, isTest)
                    expect(result.error).toMatchInlineSnapshot(
                        `"The selected email integration domain is not verified"`
                    )
                    expect(result.metrics.map(({ metric_name }) => metric_name)).toEqual(isTest ? [] : ['email_failed'])
                    expect(await emailSeriesCountedFor(result)).toEqual(isTest ? {} : { email_sender_unverified: 1 })
                    expect(await settledActivationEvents()).toEqual(
                        Array(reports).fill({
                            team: team.uuid,
                            event: 'workflows send failed',
                            properties: {
                                reason: 'unverified_domain',
                                channel: 'email',
                                workflow_id: invocation.functionId,
                            },
                        })
                    )
                }
            )
            it.each([
                ['unsupported', 'Email delivery mode not supported'],
                [
                    'mailjet',
                    "The sender's email provider is not recognized. Select a different sender in the workflow's email step.",
                ],
            ])('fails the send and reports email_failed when the provider is %s', async (provider, error) => {
                await insertIntegration(hub.postgres, team.id, {
                    id: getIntegrationId(4),
                    kind: 'email',
                    config: {
                        email: 'test@posthog.com',
                        name: 'Test User',
                        domain: 'posthog.com',
                        verified: true,
                        provider,
                    },
                })
                invocation.queueParameters = createEmailParams({ from: { integrationId: 4 } })

                const result = await service.executeSendEmail(invocation)

                expect(result.error).toBe(error)
                expect(result.metrics.map((metric) => metric.metric_name)).toEqual(['email_failed'])
                expect(ses.sent).toEqual([])
            })
            it.each([
                { budget: 'workflow', workflowLimit: true, teamCap: false },
                { budget: 'team', workflowLimit: false, teamCap: true },
            ])(
                'fails an unrecognized provider without spending the $budget sending budget',
                async ({ workflowLimit, teamCap }) => {
                    await insertIntegration(hub.postgres, team.id, {
                        id: getIntegrationId(4),
                        kind: 'email',
                        config: {
                            email: 'test@posthog.com',
                            name: 'Test User',
                            domain: 'posthog.com',
                            verified: true,
                            provider: 'mailjet',
                        },
                    })
                    const limitedService = createService(
                        { teamEmailCapMode: teamCap ? 'enforce' : 'off', teamEmailTierDailyCaps: [1] },
                        {
                            workflowEmailRateLimiter: createRateLimiter('unknown-provider-workflow-budget-test'),
                            teamEmailRateLimiter: createRateLimiter('unknown-provider-team-budget-test'),
                        }
                    )
                    if (workflowLimit) {
                        invocation.hogFunction.metadata = { email_sending_rate_limit: { count: 1, period: 'hour' } }
                    }

                    invocation.queueParameters = createEmailParams({ from: { integrationId: 4 } })
                    const failed = await limitedService.executeSendEmail(invocation)
                    invocation.queueParameters = createEmailParams({ from: { integrationId: 1 } })
                    const sent = await limitedService.executeSendEmail(invocation)

                    expect(failed.error).toBe(
                        "The sender's email provider is not recognized. Select a different sender in the workflow's email step."
                    )
                    expect(sent.finished).toBe(true)
                    expect(sent.error).toBeUndefined()
                    expect(sent.metrics.map((metric) => metric.metric_name)).toContain('email_sent')
                    expect(ses.sent.map((message) => message.from)).toEqual(['"Test User" <test@posthog.com>'])
                }
            )
            it('should send identical from and feedback forwarding args', async () => {
                // This test is important for spam classification - feedback forwarding email MUST match from email
                invocation.queueParameters = createEmailParams({
                    from: { integrationId: 1 },
                })
                const result = await service.executeSendEmail(invocation)
                expect(result.error).toBeUndefined()
                expect(ses.sent).toHaveLength(1)
                const [sent] = ses.sent
                expect(sent.from).toBe('"Test User" <test@posthog.com>')
                expect(sent.feedbackForwardingAddress).toBe('test@posthog.com')
            })
            it('should allow a valid email integration and domain', async () => {
                invocation.queueParameters = createEmailParams({
                    from: { integrationId: 1 },
                })
                const result = await service.executeSendEmail(invocation)
                expect(result.error).toBeUndefined()
            })

            it('uses and logs the sender selected for this workflow invocation', async () => {
                await insertIntegration(hub.postgres, team.id, {
                    id: getIntegrationId(4),
                    kind: 'email',
                    config: {
                        email: 'second@posthog.com',
                        name: 'Second Sender',
                        domain: 'posthog.com',
                        verified: true,
                        provider: 'ses',
                    },
                })
                invocation.id = Array.from({ length: 10 }, (_, index) => `invocation-${index}`).find(
                    (id) =>
                        selectEmailSenderIntegrationId(id, {
                            integrationId: getIntegrationId(1),
                            integrationIds: [getIntegrationId(1), getIntegrationId(4)],
                        }) === getIntegrationId(4)
                )!
                invocation.queueParameters = createEmailParams({
                    from: { integrationId: 1, integrationIds: [1, 4] },
                })

                const result = await service.executeSendEmail(invocation)

                expect(result.error).toBeUndefined()
                const [sent] = ses.sent
                expect(sent.from).toBe('"Second Sender" <second@posthog.com>')
                expect(result.logs.map((log) => log.message)).toContain(
                    'Email sent to test@example.com from Second Sender <second@posthog.com>'
                )
            })
        })
        describe('from overrides', () => {
            const maxLengthEmail = `${'a'.repeat(242)}@posthog.com`

            it.each<[string, { email?: string; name?: string }, string, string]>([
                [
                    'address on the verified domain',
                    { email: 'community@posthog.com' },
                    '"Test User" <community@posthog.com>',
                    'community@posthog.com',
                ],
                [
                    'address at the maximum length',
                    { email: maxLengthEmail },
                    `"Test User" <${maxLengthEmail}>`,
                    maxLengthEmail,
                ],
                [
                    'address with different domain casing',
                    { email: 'community@POSTHOG.com' },
                    '"Test User" <community@POSTHOG.com>',
                    'community@POSTHOG.com',
                ],
                ['name only', { name: 'Community Team' }, '"Community Team" <test@posthog.com>', 'test@posthog.com'],
                [
                    'name and address',
                    { email: 'community@posthog.com', name: 'Community Team' },
                    '"Community Team" <community@posthog.com>',
                    'community@posthog.com',
                ],
                [
                    'empty overrides fall back to the integration sender',
                    { email: '', name: '' },
                    '"Test User" <test@posthog.com>',
                    'test@posthog.com',
                ],
                [
                    'name with quotes, angle brackets and a line break kept inside the quoted name',
                    { name: '"Evil" <fake@evil.com>,\r\n Bcc:\\' },
                    '"\\"Evil\\" <fake@evil.com>, Bcc:\\\\" <test@posthog.com>',
                    'test@posthog.com',
                ],
                [
                    'non-ASCII name with quotes as an RFC 2047 encoded word',
                    { name: 'Café "Müller"' },
                    '=?UTF-8?Q?Caf=C3=A9_=22M=C3=BCller=22?= <test@posthog.com>',
                    'test@posthog.com',
                ],
            ])('applies the %s', async (_desc, fromOverride, expectedFrom, expectedFeedback) => {
                invocation.queueParameters = createEmailParams({
                    from: { integrationId: 1, ...fromOverride },
                })
                const result = await service.executeSendEmail(invocation)
                expect(result.error).toBeUndefined()
                const [sent] = ses.sent
                expect(sent.from).toBe(expectedFrom)
                expect(sent.feedbackForwardingAddress).toBe(expectedFeedback)
            })

            it.each<[string, string, string?]>([
                ['an address on an unverified domain', 'someone@evil.com'],
                ['an address on a subdomain of the verified domain', 'someone@sub.posthog.com'],
                ['a list of addresses', 'a@posthog.com, b@posthog.com'],
                ['an RFC-822 formatted address', '"Name" <a@posthog.com>'],
                ['a value that is not an email address', 'not-an-email'],
                [
                    'an address longer than the maximum length',
                    `${'a'.repeat(243)}@posthog.com`,
                    '254 characters or fewer',
                ],
                ['an overlong value that is not an email address', 'a'.repeat(255), '254 characters or fewer'],
            ])('discards %s and sends from the integration sender', async (_desc, email, expectedWarning = email) => {
                invocation.queueParameters = createEmailParams({
                    from: { integrationId: 1, email },
                })
                const result = await service.executeSendEmail(invocation)
                // Failing the send would break every step still carrying the placeholder address
                // an old sender picker wrote, so an unusable override degrades to the integration's
                // own sender. The unverified address must never reach the provider either way.
                expect(result.error).toBeUndefined()
                const [sent] = ses.sent
                expect(sent.from).toBe('"Test User" <test@posthog.com>')
                expect(result.logs.some((log) => log.level === 'warn' && log.message.includes(expectedWarning))).toBe(
                    true
                )
            })
        })
        describe('email sending', () => {
            it('should send an email', async () => {
                const result = await service.executeSendEmail(invocation)
                expect(result.error).toBeUndefined()
                expect(ses.sent).toEqual([
                    expect.objectContaining({
                        from: '"Test User" <test@posthog.com>',
                        feedbackForwardingAddress: 'test@posthog.com',
                        to: ['"Test User" <test@example.com>'],
                        subject: 'Test Subject',
                        text: 'Test Text',
                    }),
                ])
            })
        })
        describe('SES throttle handling', () => {
            // SES throttle responses become reschedule-with-backoff rather than
            // permanent failures. The local Valkey bucket already gates dequeue;
            // this path is the safety net for when SES disagrees with our estimate.
            // Retryable: TooManyRequestsException (SES v2's rate-limit class) and
            // ThrottlingException (generic AWS SDK throttle name surfaced from
            // the transport layer). SendingPausedException is *not* retryable —
            // it signals a reputation/account-state issue that needs operator
            // attention, not a 500ms reschedule.
            const tooManyRequests: FakeSesFault = {
                status: 429,
                type: 'TooManyRequestsException',
                message: 'Too many requests',
            }
            const throttleCases: Array<[string, FakeSesFault]> = [
                ['TooManyRequestsException', tooManyRequests],
                ['ThrottlingException', { status: 400, type: 'ThrottlingException', message: 'Rate exceeded' }],
            ]
            it.each(throttleCases)('reschedules instead of failing when SES returns %s', async (_name, fault) => {
                ses.failWith(fault)
                const now = Date.now()
                const clock = jest.spyOn(Date, 'now').mockReturnValue(now)
                const result = await service.executeSendEmail(invocation).finally(() => clock.mockRestore())

                expect(result.error).toBeUndefined()
                expect(result.finished).toBe(false)
                expect(result.parked).toBe(true)
                expect(result.invocation.queueScheduledAt).toBeDefined()
                const scheduledMs = result.invocation.queueScheduledAt!.toMillis()
                expect(scheduledMs).toBeGreaterThanOrEqual(now + 500)
                expect(scheduledMs).toBeLessThan(now + 1000)
                expect(result.invocation.queueParameters).toEqual(invocation.queueParameters)
                expect(result.invocation.queueMetadata).toEqual(invocation.queueMetadata)
                // No business metric emitted on throttle — the eventual retry
                // will produce email_sent.
                expect(result.metrics ?? []).toEqual([])
            })

            it('fails an editor test send on a throttle, because it runs inline and cannot wait for a reschedule', async () => {
                ses.failWith(tooManyRequests)

                const result = await service.executeSendEmail(invocation, true)

                expect({ finished: result.finished, error: result.error, sent: ses.sent.length }).toEqual({
                    finished: true,
                    error: expect.stringContaining('Too many requests'),
                    sent: 0,
                })
            })

            it('keeps the send priority class across a throttle reschedule', async () => {
                // A bulk send enters the email queue at priority 1. On an SES throttle the job is
                // rescheduled on the email queue, so its priority must stay 1 — resetting it to the
                // fast-lane value 0 would let throttled bulk bursts jump ahead of transactional sends,
                // which is exactly the traffic the fast lane exists to protect.
                invocation.queuePriority = 1
                ses.failWith(tooManyRequests)

                const result = await service.executeSendEmail(invocation)

                expect(result.finished).toBe(false)
                expect(result.invocation.queueScheduledAt).toBeDefined()
                expect(result.invocation.queuePriority).toBe(1)
            })

            type SesAnswer = { status: number; type: string; message: string } | 'drop-connection'
            it.each<[string, SesAnswer, string]>([
                ['MessageRejected', { status: 400, type: 'MessageRejected', message: 'Rejected' }, 'MessageRejected'],
                ...[
                    'MailFromDomainNotVerifiedException',
                    'AccountSuspendedException',
                    'SendingPausedException',
                    'LimitExceededException',
                    'BadRequestException',
                ].map((name): [string, SesAnswer, string] => [
                    name,
                    { status: 400, type: name, message: `${name} answer` },
                    name,
                ]),
                [
                    'NotFoundException',
                    { status: 404, type: 'NotFoundException', message: 'No such set' },
                    'NotFoundException',
                ],
                [
                    'an error name SES does not document',
                    { status: 500, type: 'InternalFailure', message: 'Internal failure' },
                    'may_have_sent',
                ],
                ['a dropped connection', 'drop-connection', 'may_have_sent'],
            ])('fails the job without a resend when SES answers %s, and counts it', async (_name, fault, counted) => {
                const before = await metricValue('cdp_ses_send_results_total', { result: counted })
                ses.failWith(fault)

                const result = await service.executeSendEmail(invocation)

                expect({
                    finished: result.finished,
                    rescheduledAt: result.invocation.queueScheduledAt,
                    error: result.error,
                    failed: result.metrics.map((metric) => metric.metric_name),
                    counted: (await metricValue('cdp_ses_send_results_total', { result: counted })) - before,
                }).toEqual({
                    finished: true,
                    rescheduledAt: invocation.queueScheduledAt,
                    error: expect.stringMatching(
                        typeof fault === 'string'
                            ? /^Failed to send email via SES: /
                            : `Failed to send email via SES: ${fault.message}`
                    ),
                    failed: ['email_failed'],
                    counted: 1,
                })
            })

            it.each([
                [
                    'fails the job without a resend',
                    'on',
                    (teamId: number) => `${teamId}`,
                    { error: 'Failed to send email via SES: Internal failure', sent: 1 },
                ],
                [
                    'resends the email as the SDK retries',
                    'off',
                    (teamId: number) => `${teamId + 1}`,
                    { error: undefined, sent: 2 },
                ],
            ])(
                '%s when SES records the email and answers 500, for a team %s the one-attempt list',
                async (_name, _list, listFor, expected) => {
                    ses.failOnce({
                        acceptedThen: { status: 500, type: 'InternalFailure', message: 'Internal failure' },
                    })

                    const result = await createService({
                        sesOneAttemptTeams: listFor(invocation.teamId),
                    }).executeSendEmail(invocation)

                    expect({ finished: result.finished, error: result.error, sent: ses.sent.length }).toEqual({
                        finished: true,
                        ...expected,
                    })
                }
            )

            it.each(throttleCases)('counts an SES send that fails with %s as throttled', async (_name, fault) => {
                const labels = { result: 'throttled' }
                const before = await metricValue('cdp_ses_send_results_total', labels)
                ses.failWith(fault)

                await service.executeSendEmail(invocation)

                expect(await metricValue('cdp_ses_send_results_total', labels)).toBe(before + 1)
            })
        })

        describe('queue-to-send latency', () => {
            // The job was created a minute ago and rescheduled after a throttle, so it became due again 5 seconds ago.
            // Running the email step clones the invocation, which resets queueScheduledAt before the send.
            const transactionalSend = (): void => {
                invocation.state.globals.event.event = '$transactional_email'
                invocation.hogFunction.metadata = { message_category_type: 'transactional' }
            }

            it.each([
                ['workflow', 'bulk', 'false', 'its rescheduled time', (): void => {}, 5_000, 60_000],
                ['transactional_api', 'fast', 'false', 'its creation', transactionalSend, 60_000, Infinity],
                [
                    'transactional_api',
                    'fast',
                    'false',
                    'its scheduled time when it was scheduled',
                    (): void => {
                        transactionalSend()
                        invocation.state.scheduledAt = DateTime.utc().minus({ seconds: 30 }).toISO()!
                    },
                    30_000,
                    60_000,
                ],
                [
                    'transactional_api',
                    'fast',
                    'false',
                    'its acceptance',
                    (): void => {
                        transactionalSend()
                        invocation.state.acceptedAt = DateTime.utc().minus({ seconds: 120 }).toISO()
                    },
                    120_000,
                    Infinity,
                ],
                // Alerts leave out a wait that the team sending cap causes on purpose.
                [
                    'transactional_api',
                    'fast',
                    'true',
                    'its creation after a team cap delay',
                    (): void => {
                        transactionalSend()
                        invocation.queueMetadata = { teamCapped: true }
                    },
                    60_000,
                    Infinity,
                ],
            ])(
                'observes the wait of a retried %s send on the %s lane with team_capped=%s from %s',
                async (source, priorityClass, teamCapped, _from, setUp, minWaitMs, maxWaitMs) => {
                    setUp()
                    invocation.queue = 'email'
                    invocation.queueCreatedAt = DateTime.utc().minus({ seconds: 60 })
                    invocation.queueDueAt = DateTime.utc().minus({ seconds: 5 })
                    invocation.queueScheduledAt = undefined
                    const name = 'cdp_email_queue_to_send_ms'
                    const labels = {
                        source,
                        priority_class: priorityClass,
                        team_capped: teamCapped,
                        with_files: 'false',
                    }
                    const countBefore = await metricValue(name, labels, `${name}_count`)
                    const sumBefore = await metricValue(name, labels, `${name}_sum`)

                    await service.executeSendEmail(invocation)

                    expect(await metricValue(name, labels, `${name}_count`)).toBe(countBefore + 1)
                    const waitMs = (await metricValue(name, labels, `${name}_sum`)) - sumBefore
                    expect(waitMs).toBeGreaterThanOrEqual(minWaitMs)
                    expect(waitMs).toBeLessThan(maxWaitMs)
                }
            )
        })

        describe('accept-to-SES latency', () => {
            const name = 'cdp_email_accept_to_ses_ms'

            const startClockAdvancingSes = async (
                upstreamEndpoint: string,
                onAccepted: () => void
            ): Promise<{ endpoint: string; close: () => Promise<void> }> => {
                const upstream = new URL(upstreamEndpoint)
                const server = createServer((req, res) => {
                    const proxyReq = httpRequest(
                        {
                            hostname: upstream.hostname,
                            port: upstream.port,
                            method: req.method,
                            path: req.url,
                            headers: { ...req.headers, host: upstream.host },
                        },
                        (proxyRes) => {
                            if (proxyRes.statusCode === 200) {
                                onAccepted()
                            }
                            res.writeHead(proxyRes.statusCode ?? 500, proxyRes.headers)
                            proxyRes.pipe(res)
                        }
                    )
                    req.pipe(proxyReq)
                })
                await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
                const { port } = server.address() as AddressInfo
                return {
                    endpoint: `http://127.0.0.1:${port}`,
                    close: () => new Promise<void>((resolve) => server.close(() => resolve())),
                }
            }

            it.each([
                [
                    'transactional_api',
                    'fast',
                    'pooled',
                    '',
                    10,
                    20,
                    20,
                    35,
                    (nowMs: number): void => {
                        invocation.state.globals.event.event = '$transactional_email'
                        invocation.hogFunction.metadata = { message_category_type: 'transactional' }
                        invocation.state.acceptedAt = DateTime.fromMillis(nowMs - 10, { zone: 'utc' }).toISO()!
                    },
                ],
                [
                    'transactional_api',
                    'fast',
                    'one_attempt',
                    'match_team',
                    15,
                    30,
                    35,
                    50,
                    (nowMs: number): void => {
                        invocation.state.globals.event.event = '$transactional_email'
                        invocation.hogFunction.metadata = { message_category_type: 'transactional' }
                        invocation.state.acceptedAt = DateTime.fromMillis(nowMs - 15, { zone: 'utc' }).toISO()!
                    },
                ],
                [
                    'workflow',
                    'bulk',
                    'pooled',
                    '',
                    5,
                    10,
                    10,
                    20,
                    (nowMs: number): void => {
                        invocation.queueDueAt = DateTime.fromMillis(nowMs - 5, { zone: 'utc' })
                    },
                ],
            ] as const)(
                'observes sub-100ms %s %s (%s) accept-to-SES latency in the right bucket',
                async (
                    source,
                    priorityClass,
                    mode,
                    oneAttemptTeams,
                    queueMs,
                    sesMs,
                    lowerBucket,
                    matchingBucket,
                    setUp
                ) => {
                    const nowMs = Date.parse('2026-12-04T12:00:00.000Z')
                    pinDate(nowMs)
                    const timedSes = await startClockAdvancingSes(ses.endpoint, () => jest.setSystemTime(nowMs + sesMs))
                    try {
                        invocation.queue = 'email'
                        invocation.queueCreatedAt = DateTime.fromMillis(nowMs - 1_000, { zone: 'utc' })
                        invocation.queueDueAt = DateTime.fromMillis(nowMs - 1_000, { zone: 'utc' })
                        setUp(nowMs)

                        const labels = {
                            source,
                            priority_class: priorityClass,
                            with_files: 'false',
                            mode,
                        }
                        const countBefore = await metricValue(name, labels, `${name}_count`)
                        const sumBefore = await metricValue(name, labels, `${name}_sum`)
                        const lowerBefore = await metricValue(name, { ...labels, le: lowerBucket }, `${name}_bucket`)
                        const matchBefore = await metricValue(name, { ...labels, le: matchingBucket }, `${name}_bucket`)

                        const activeService = createService({
                            sesEndpoint: timedSes.endpoint,
                            sesOneAttemptTeams: oneAttemptTeams === 'match_team' ? `${invocation.teamId}` : '',
                        })
                        const result = await activeService.executeSendEmail(invocation)

                        expect(result.error).toBeUndefined()
                        expect(await metricValue(name, labels, `${name}_count`)).toBe(countBefore + 1)
                        expect(await metricValue(name, labels, `${name}_sum`)).toBe(sumBefore + queueMs + sesMs)
                        expect(await metricValue(name, { ...labels, le: lowerBucket }, `${name}_bucket`)).toBe(
                            lowerBefore
                        )
                        expect(await metricValue(name, { ...labels, le: matchingBucket }, `${name}_bucket`)).toBe(
                            matchBefore + 1
                        )
                    } finally {
                        await timedSes.close()
                        jest.useRealTimers()
                    }
                }
            )

            it.each([
                [
                    'SES refuses the send',
                    false,
                    { status: 400, type: 'MessageRejected', message: 'Rejected' } as FakeSesFault,
                    1,
                ],
                [
                    'SES throttles the send',
                    false,
                    { status: 429, type: 'ThrottlingException', message: 'Rate exceeded' } as FakeSesFault,
                    1,
                ],
                ['the send is a test send', true, null, 0],
            ])(
                'does not observe cdp_email_accept_to_ses_ms when %s',
                async (_desc, isTest, fault, expectedQueueToSendDelta) => {
                    invocation.queue = 'email'
                    invocation.state.globals.event.event = '$transactional_email'
                    invocation.hogFunction.metadata = { message_category_type: 'transactional' }
                    invocation.state.acceptedAt = DateTime.utc().minus({ milliseconds: 40 }).toISO()!
                    if (fault) {
                        ses.failWith(fault)
                    }

                    const queueLabels = {
                        source: 'transactional_api',
                        priority_class: 'fast',
                        team_capped: 'false',
                        with_files: 'false',
                    }
                    const acceptBefore = await metricTotal(name, {}, `${name}_count`)
                    const queueBefore = await metricValue(
                        'cdp_email_queue_to_send_ms',
                        queueLabels,
                        'cdp_email_queue_to_send_ms_count'
                    )

                    await service.executeSendEmail(invocation, isTest)

                    expect(await metricTotal(name, {}, `${name}_count`)).toBe(acceptBefore)
                    expect(
                        await metricValue('cdp_email_queue_to_send_ms', queueLabels, 'cdp_email_queue_to_send_ms_count')
                    ).toBe(queueBefore + expectedQueueToSendDelta)
                }
            )
        })

        describe('workflow sending rate limit', () => {
            let limitedService: EmailService

            beforeEach(() => {
                limitedService = createService(
                    {},
                    { workflowEmailRateLimiter: createRateLimiter('workflow-email-rate-test') }
                )
            })

            const limitTo = (count: number, period: 'minute' | 'hour'): void => {
                invocation.hogFunction.metadata = { email_sending_rate_limit: { count, period } }
            }

            type TimedSend = {
                result: Awaited<ReturnType<EmailService['executeSendEmail']>>
                before: number
                after: number
            }

            const timedSend = async (
                send: () => ReturnType<EmailService['executeSendEmail']> = () =>
                    limitedService.executeSendEmail(invocation)
            ): Promise<TimedSend> => {
                const before = Date.now()
                const result = await send()
                return { result, before, after: Date.now() }
            }

            const sendUntilDenied = async (): Promise<TimedSend> => {
                for (let attempt = 0; attempt < 5; attempt++) {
                    const send = await timedSend()
                    if (!send.result.finished) {
                        return send
                    }
                }
                throw new Error('The workflow sending limit never denied a send')
            }

            const parkedAt = (send: TimedSend): number => send.result.invocation.queueScheduledAt!.toMillis()

            let frozenClock: jest.SpyInstance | undefined
            const freezeClock = (): void => {
                frozenClock = jest.spyOn(Date, 'now').mockReturnValue(Date.now())
            }

            afterEach(() => {
                frozenClock?.mockRestore()
                frozenClock = undefined
            })

            it('reschedules a denied send with its email payload and no business metric', async () => {
                freezeClock()
                limitTo(30, 'minute')

                const denied = await sendUntilDenied()
                const { result } = denied

                expect(ses.sent).toHaveLength(1)
                expect(result.error).toBeUndefined()
                expect(result.finished).toBe(false)
                // The reschedule must carry the email payload forward: without queueParameters the
                // retry has nothing to send and the throttled email is dropped rather than delayed.
                expect(result.invocation.queueParameters).toEqual(invocation.queueParameters)
                expect(result.invocation.queueMetadata).toEqual(invocation.queueMetadata)
                expect(parkedAt(denied)).toBeGreaterThan(denied.before)
                expect(parkedAt(denied)).toBeLessThanOrEqual(denied.after + 2000)
                expect(result.metrics ?? []).toEqual([])
            })

            it.each([
                ['2s slots at 30 a minute', 30, 2000],
                ['sub-second slots at 120 a minute', 120, 500],
            ])('parks consecutive denials exactly one slot apart: %s', async (_name, count, slotMs) => {
                freezeClock()
                limitTo(count, 'minute')

                const first = await sendUntilDenied()
                const next = [await timedSend(), await timedSend()]

                next.forEach((denied, index) => {
                    expect(denied.result.finished).toBe(false)
                    const driftMs = parkedAt(denied) - parkedAt(first) - (index + 1) * slotMs
                    const callMs = first.after - first.before + (denied.after - denied.before)
                    expect(Math.abs(driftMs)).toBeLessThanOrEqual(callMs + 1)
                })
            })

            it('scatters a backlog that overflows the reservation horizon', async () => {
                limitTo(1, 'hour')
                await sendUntilDenied()

                const parks: number[] = []
                for (let i = 0; i < 20; i++) {
                    const denied = await timedSend()
                    expect(denied.result.finished).toBe(false)
                    expect(parkedAt(denied)).toBeGreaterThanOrEqual(denied.before + 60 * 60 * 1000)
                    expect(parkedAt(denied)).toBeLessThanOrEqual(denied.after + 2 * 60 * 60 * 1000)
                    parks.push(parkedAt(denied))
                }

                expect(Math.max(...parks) - Math.min(...parks)).toBeGreaterThan(10 * 60 * 1000)
            })

            it('retries on the clamped token interval when the limiter cannot be reached', async () => {
                limitedService = createService(
                    {},
                    { workflowEmailRateLimiter: new RateLimiterService(unreachableValkey, { name: 'unreachable' }) }
                )
                limitTo(120, 'minute')

                const denied = await timedSend()

                expect(ses.sent).toEqual([])
                expect(denied.result.finished).toBe(false)
                expect(parkedAt(denied)).toBeGreaterThanOrEqual(denied.before + 1000)
                expect(parkedAt(denied)).toBeLessThanOrEqual(denied.after + 2000)
            })

            it('sends a burst of one second of budget, then parks only the workflow over its limit', async () => {
                freezeClock()
                limitTo(61, 'minute')

                const burst = [await timedSend(), await timedSend()]
                const denied = await timedSend()

                expect(burst.map((send) => send.result.finished)).toEqual([true, true])
                expect(denied.result.finished).toBe(false)
                expect(parkedAt(denied)).toBeLessThanOrEqual(denied.after + 1000)

                const otherWorkflow = createExampleInvocation({ team_id: team.id, id: 'function-2' })
                otherWorkflow.state.vmState = { stack: [] } as any
                otherWorkflow.queueParameters = createEmailParams({ from: { integrationId: 1 } })
                otherWorkflow.hogFunction.metadata = invocation.hogFunction.metadata
                const other = await limitedService.executeSendEmail(otherWorkflow)

                expect(other.finished).toBe(true)
                expect(ses.sent).toHaveLength(3)
            })

            it.each([
                ['no rate limit is configured', (): void => void (invocation.hogFunction.metadata = {})],
                [
                    'the configured value is malformed',
                    (): void =>
                        void (invocation.hogFunction.metadata = { email_sending_rate_limit: { count: 'lots' } }),
                ],
            ])('sends without pacing when %s', async (_name, setup) => {
                setup()

                const results = [
                    await limitedService.executeSendEmail(invocation),
                    await limitedService.executeSendEmail(invocation),
                ]

                expect(results.map((result) => [result.finished, result.error])).toEqual([
                    [true, undefined],
                    [true, undefined],
                ])
                expect(ses.sent).toHaveLength(2)
            })

            it('skips the limit for test sends', async () => {
                limitTo(1, 'minute')
                await sendUntilDenied()

                const testSend = await timedSend(() => limitedService.executeSendEmail(invocation, true))

                expect(testSend.result.finished).toBe(true)
                expect(ses.sent).toHaveLength(2)
            })
        })

        // A workflow over its sending limit must not crowd out anyone else: every denied
        // send parks on its own future slot instead of retrying every second, and a
        // workflow without a limit keeps sending right past the parked backlog.
        describe('a denied backlog cannot crowd out other sends', () => {
            it('spreads denied sends over distinct future slots and leaves unlimited workflows untouched', async () => {
                const realLimitedService = createService(
                    {},
                    { workflowEmailRateLimiter: createRateLimiter('workflow-email-backlog-test') }
                )

                // 6/minute: refill 0.1 tokens/s, burst capacity 1. Slow enough that the test's
                // own wall-clock time cannot refill a token between the denials below.
                invocation.hogFunction.metadata = { email_sending_rate_limit: { count: 6, period: 'minute' } }

                const first = await realLimitedService.executeSendEmail(invocation)
                expect(first.finished).toBe(true)

                const parkedAt: number[] = []
                for (let i = 0; i < 4; i++) {
                    const denied = await realLimitedService.executeSendEmail(invocation)
                    expect(denied.finished).toBe(false)
                    parkedAt.push(denied.invocation.queueScheduledAt!.toMillis())
                }

                // Each denial must hold its own slot, one token interval (10s) apart. If the
                // parks all landed in the same window, the gaps between them would be near
                // zero or negative and the backlog would wake as one herd.
                for (let i = 1; i < parkedAt.length; i++) {
                    const gapMs = parkedAt[i] - parkedAt[i - 1]
                    expect(gapMs).toBeGreaterThan(9_000)
                    expect(gapMs).toBeLessThan(11_000)
                }

                // A workflow without a limit on the same team sends immediately, regardless of
                // the backlog next to it.
                const other = createExampleInvocation({ team_id: team.id, id: 'function-b' })
                other.id = 'invocation-b'
                other.state.vmState = { stack: [] } as any
                other.queueParameters = createEmailParams({ from: { integrationId: 1 } })
                const otherResult = await realLimitedService.executeSendEmail(other)

                expect(otherResult.finished).toBe(true)
                expect(ses.sent).toHaveLength(2)
            })
        })

        describe('parseTierCaps', () => {
            it.each([
                ['a whole table', '50,200', [50, 200]],
                // A decimal cap would make a claim fractional, and the limiter floors its grant
                // while the caller compares against the unfloored request. The claim then charges
                // the bucket and reads back as a denial, which starves the team on every retry.
                ['a decimal cap', '50,2.5', []],
                ['a zero cap', '50,0', []],
                ['nonsense', 'fifty', []],
            ])('%s', (_name, value, expected) => {
                expect(parseTierCaps(value)).toEqual(expected)
            })
        })

        describe('team sending cap (enforce mode)', () => {
            let limiter: RateLimiterService

            beforeEach(() => {
                limiter = createRateLimiter('team-email-cap-test')
            })

            afterEach(() => {
                jest.restoreAllMocks()
            })

            // A team without a workflows config row is on tier 0, so its cap is the first entry.
            const createCappedService = (dailyCap: number, teamLimiter = limiter): EmailService =>
                createService(
                    { teamEmailCapMode: 'enforce', teamEmailTierDailyCaps: [dailyCap] },
                    { teamEmailRateLimiter: teamLimiter }
                )

            const drainTeamCap = async (teamId: number, dailyCap: number, tokensLeft = 0): Promise<void> => {
                const bucket = teamEmailCapBucket(teamId, dailyCap)
                await limiter.claimUpTo({ ...bucket, requested: dailyCap - tokensLeft })
            }

            it.each([
                ['parks exactly on a reserved slot', 200, 432_000, 432_000],
                ['spreads an overflow wake across the horizon', 10, 60 * 60 * 1000, 2 * 60 * 60 * 1000],
            ])('%s', async (_name, dailyCap, minMs, maxMs) => {
                const cappedService = createCappedService(dailyCap)
                const drainedAt = Date.now()
                await drainTeamCap(team.id, dailyCap)

                const result = await cappedService.executeSendEmail(invocation)
                const after = Date.now()

                expect(ses.sent).toEqual([])
                expect(result.error).toBeUndefined()
                expect(result.finished).toBe(false)
                // The reschedule must carry the email payload forward, same as the workflow limit.
                expect(result.invocation.queueParameters).toEqual(invocation.queueParameters)
                // The flag labels the eventual send's queue wait, so alerts can leave out the cap delay.
                expect(result.invocation.queueMetadata).toMatchObject({ ...invocation.queueMetadata, teamCapped: true })
                const scheduledMs = result.invocation.queueScheduledAt!.toMillis()
                expect(scheduledMs).toBeGreaterThanOrEqual(drainedAt + minMs)
                expect(scheduledMs).toBeLessThanOrEqual(after + maxMs)
                // A real denial names the cap it hit, which is what makes the limiter-fault case
                // below distinguishable to the customer reading the run's logs.
                expect(result.logs.map((log) => log.message).join(' ')).toContain('reached its email sending limit of')
            })

            describe('a job the previous release rescheduled', () => {
                it.each([
                    ['a team cap delay', { originQueue: 'hogflow', originPriority: 2, teamCapped: true }],
                    [
                        'a failed suppression lookup',
                        { originQueue: 'hogflow', originPriority: 2, suppressionLookupAttempts: 1 },
                    ],
                    ['an SES throttle', { originQueue: 'hogflow', originPriority: 2 }],
                ])(
                    'is charged to the team budget and sent after %s',
                    async (_name, queueMetadataWrittenByThePreviousRelease) => {
                        const sender = createCappedService(2)
                        const storedByThePreviousRelease = Buffer.from(
                            JSON.stringify({
                                state: invocation.state,
                                queueParameters: invocation.queueParameters,
                                queueMetadata: queueMetadataWrittenByThePreviousRelease,
                            })
                        )
                        const dequeued = v2JobToInvocation({
                            id: invocation.id,
                            teamId: invocation.teamId,
                            functionId: invocation.functionId,
                            queueName: 'email',
                            priority: 0,
                            scheduled: DateTime.now(),
                            created: DateTime.now(),
                            parentRunId: null,
                            transitionCount: 1,
                            state: storedByThePreviousRelease,
                            distinctId: null,
                            personId: null,
                            actionId: null,
                            cancelRequestedAt: null,
                        } as unknown as CyclotronV2DequeuedJob)

                        const result = await sender.executeSendEmail({
                            ...invocation,
                            queueParameters:
                                dequeued.queueParameters as CyclotronJobInvocationHogFunction['queueParameters'],
                            queueMetadata: dequeued.queueMetadata,
                        })

                        expect(result.error).toBeUndefined()
                        expect(result.finished).toBe(true)
                        expect(deliveredTo(ses, 'test@example.com')).toHaveLength(1)
                        expect(await sendsLeftInTheTeamBudget(sender)).toBe(1)
                    }
                )
            })

            it('retries on the token bucket cadence when the limiter cannot be reached', async () => {
                // An unreachable Valkey denies with no horizon. Parking on the daily cap's pacing
                // interval would hold the email long after the limiter recovered.
                jest.spyOn(Math, 'random').mockReturnValue(0)
                const cappedService = createCappedService(
                    200,
                    new RateLimiterService(unreachableValkey, { name: 'unreachable' })
                )

                const before = Date.now()
                const result = await cappedService.executeSendEmail(invocation)
                const after = Date.now()

                expect(ses.sent).toEqual([])
                expect(result.finished).toBe(false)
                const scheduledMs = result.invocation.queueScheduledAt!.toMillis()
                expect(scheduledMs).toBeGreaterThanOrEqual(before + 5 * 60 * 1000)
                expect(scheduledMs).toBeLessThanOrEqual(after + 5 * 60 * 1000)
                // No cap was reached, so the customer must not be told they hit one.
                const messages = result.logs.map((log) => log.message).join(' ')
                expect(messages).not.toContain('reached its email sending limit')
                expect(messages).toContain("Could not check this project's email sending limit")
            })

            describe('per-project delay metrics', () => {
                const metricNames = (result: CyclotronJobInvocationResult): string[] =>
                    result.metrics.map((metric) => metric.metric_name)

                it('counts an email once however many times the limit delays it', async () => {
                    const cappedService = createCappedService(10)
                    await drainTeamCap(team.id, 10)

                    const versioned = {
                        ...invocation,
                        state: { ...invocation.state, renderedWorkflowVersion: 3 },
                    }
                    const first = await cappedService.executeSendEmail(versioned)
                    const second = await cappedService.executeSendEmail(first.invocation)

                    expect(first.metrics).toEqual([
                        expect.objectContaining({
                            metric_name: 'email_sending_limit_delayed',
                            app_source_version: { id: invocation.functionId, version: 3 },
                        }),
                    ])
                    expect(metricNames(second)).toEqual([])
                })

                it('counts a later email step the limit holds, even with an earlier hold carried over', async () => {
                    const cappedService = createCappedService(10)
                    await drainTeamCap(team.id, 10)
                    const firstStep = await cappedService.executeSendEmail({
                        ...invocation,
                        state: { ...invocation.state, actionId: 'email-1' },
                    })

                    const laterStep = await cappedService.executeSendEmail({
                        ...invocation,
                        state: { ...invocation.state, actionId: 'email-2' },
                        queueMetadata: firstStep.invocation.queueMetadata,
                    })

                    expect(metricNames(laterStep)).toEqual(['email_sending_limit_delayed'])
                })

                it('does not count a wait on an unreachable limiter as a limit delay', async () => {
                    const cappedService = createCappedService(
                        200,
                        new RateLimiterService(unreachableValkey, { name: 'unreachable' })
                    )

                    const result = await cappedService.executeSendEmail(invocation)

                    expect(result.finished).toBe(false)
                    expect(metricNames(result)).toEqual([])
                })

                describe('when a held email is sent', () => {
                    const heldVersion = { version: 3 }

                    const holdThenSend = async (
                        minutesHeld: number,
                        sesFault: FakeSesFault | null = null
                    ): Promise<CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction>> => {
                        const heldAt = Date.now()
                        jest.spyOn(Date, 'now').mockReturnValue(heldAt)
                        await drainTeamCap(team.id, 10)
                        const held = await createCappedService(10).executeSendEmail(versionedInvocation())
                        const refilledLimiter = createRateLimiter('team-email-cap-refilled')
                        jest.spyOn(Date, 'now').mockReturnValue(heldAt + minutesHeld * 60_000)
                        ses.failWith(sesFault)
                        return await createCappedService(200, refilledLimiter).executeSendEmail(held.invocation)
                    }

                    const versionedInvocation = (): CyclotronJobInvocationHogFunction => ({
                        ...invocation,
                        state: { ...invocation.state, renderedWorkflowVersion: heldVersion.version },
                    })

                    it.each<[string, number, boolean, FakeSesFault | null]>([
                        ['more than an hour earlier', 61, true, null],
                        ['exactly an hour earlier', 60, false, null],
                        ['less than an hour earlier', 59, false, null],
                        [
                            'more than an hour earlier, unless SES rejects it',
                            61,
                            false,
                            { status: 400, type: 'MessageRejected', message: 'Rejected' },
                        ],
                    ])('marks a send the limit first held %s', async (_name, minutesHeld, overAnHour, sesFault) => {
                        const result = await holdThenSend(minutesHeld, sesFault)

                        expect(result.finished).toBe(true)
                        expect(
                            result.metrics.filter((m) => m.metric_name === 'email_sending_limit_delayed_over_1h')
                        ).toEqual(
                            overAnHour
                                ? [
                                      expect.objectContaining({
                                          app_source_version: {
                                              id: invocation.functionId,
                                              version: heldVersion.version,
                                          },
                                      }),
                                  ]
                                : []
                        )
                    })

                    it.each([
                        ['before the hour, retried after it', 59],
                        ['after the hour', 61],
                    ])('marks only the send SES accepts when it throttles %s', async (_name, minutesHeld) => {
                        const throttled = await holdThenSend(minutesHeld, {
                            status: 429,
                            type: 'TooManyRequestsException',
                            message: 'Too many requests',
                        })
                        jest.spyOn(Date, 'now').mockReturnValue(Date.now() + 2 * 60_000)
                        ses.failWith(null)
                        const sent = await createCappedService(
                            200,
                            createRateLimiter('team-email-cap-retry')
                        ).executeSendEmail(throttled.invocation)

                        expect(throttled.finished).toBe(false)
                        expect(metricNames(throttled)).not.toContain('email_sending_limit_delayed_over_1h')
                        expect(sent.finished).toBe(true)
                        expect(metricNames(sent)).toEqual(
                            expect.arrayContaining(['email_sent', 'email_sending_limit_delayed_over_1h'])
                        )
                        expect(
                            metricNames(sent).filter((name) => name === 'email_sending_limit_delayed_over_1h')
                        ).toHaveLength(1)
                    })
                })
            })

            it('sends while the team has budget left', async () => {
                const result = await createCappedService(200).executeSendEmail(invocation)

                expect(result.finished).toBe(true)
                expect(ses.sent).toHaveLength(1)
            })

            // A team over its tier cap must not slow anyone else down: its denied sends get
            // their own future slots instead of all waking together, and another team's send
            // goes straight out.
            it('spreads a capped team over distinct slots while another team keeps sending', async () => {
                const dailyCap = 8640
                const enforcedService = createCappedService(dailyCap)

                // Drain the capped team's bucket so every send below is a denial. The
                // 0.1 tokens/s refill makes the slot spacing 10s, far above test wall-clock.
                await drainTeamCap(team.id, dailyCap)

                const parkedAt: number[] = []
                for (let i = 0; i < 4; i++) {
                    const denied = await enforcedService.executeSendEmail(invocation)
                    expect(denied.finished).toBe(false)
                    parkedAt.push(denied.invocation.queueScheduledAt!.toMillis())
                }
                // Distinct slots one token interval apart, not a herd at the shared horizon.
                for (let i = 1; i < parkedAt.length; i++) {
                    const gapMs = parkedAt[i] - parkedAt[i - 1]
                    expect(gapMs).toBeGreaterThan(9_000)
                    expect(gapMs).toBeLessThan(11_000)
                }

                // A second team's buckets are cold, so its send goes straight out. Tier caps
                // isolate per team; the capped team's backlog must not reach anyone else.
                const otherTeam = (await createTestTeamFixture(hub.postgres)).team
                await insertIntegration(hub.postgres, otherTeam.id, {
                    id: otherTeam.id + 1,
                    kind: 'email',
                    config: {
                        email: 'test@posthog.com',
                        name: 'Test User',
                        domain: 'posthog.com',
                        verified: true,
                        provider: 'ses',
                    },
                })
                const other = createExampleInvocation({ team_id: otherTeam.id, id: 'function-other-team' })
                other.id = 'invocation-other-team'
                other.state.vmState = { stack: [] } as any
                other.queueParameters = createEmailParams()
                other.queueParameters.from = { integrationId: otherTeam.id + 1 }
                const otherResult = await enforcedService.executeSendEmail(other)

                expect(otherResult.finished).toBe(true)
                expect(ses.sent).toHaveLength(1)
            })

            it('charges a transactional send against the bucket without delaying it', async () => {
                const dailyCap = 50
                const enforcedService = createCappedService(dailyCap)
                const sendFor = (id: string, transactional: boolean): CyclotronJobInvocationHogFunction => {
                    const next = createExampleInvocation({ team_id: team.id, id: `function-${id}` })
                    next.id = `invocation-${id}`
                    next.state.vmState = { stack: [] } as any
                    next.queueParameters = createEmailParams({ from: { integrationId: 1 } })
                    if (transactional) {
                        next.hogFunction.metadata = { message_category_type: 'transactional' }
                    }
                    return next
                }

                // Leave one token, so the next send can show the charge before the cap closes.
                await drainTeamCap(team.id, dailyCap, 1)

                // The charge: this send takes the last token rather than riding past the bucket.
                const charged = await enforcedService.executeSendEmail(sendFor('charged', true))
                expect(charged.finished).toBe(true)
                expect(ses.sent).toHaveLength(1)

                // Control: the cap really is closed now, so a marketing send parks.
                const marketing = await enforcedService.executeSendEmail(sendFor('marketing', false))
                expect(marketing.finished).toBe(false)
                expect(ses.sent).toHaveLength(1)

                // The exemption: a transactional send still goes out against the closed cap.
                const transactional = await enforcedService.executeSendEmail(sendFor('transactional', true))
                expect(transactional.finished).toBe(true)
                expect(transactional.invocation.queueScheduledAt).toBeUndefined()
                expect(ses.sent).toHaveLength(2)
                expect(transactional.logs.map((log) => log.message).join(' ')).not.toContain(
                    'reached its email sending limit'
                )
            })
        })

        describe('global SES bucket', () => {
            let bucket: SesBucket
            let chargesBeforeReadsValkey: RedisV2 | undefined

            const bucketOn = (valkey: RedisV2): SesBucket => ({
                limiter: new RateLimiterService(valkey, { name: 'ses-copies-test' }),
                key: `@posthog-test/ses/global/${randomUUID()}`,
                capacity: 10,
                refillPerSecond: 0,
            })

            const tokensLeft = (capacity = 10): Promise<number> =>
                bucket.limiter.claimUpTo({ ...bucket, capacity, requested: capacity })

            beforeEach(() => {
                chargesBeforeReadsValkey ??= limiterValkeyPool(1)
                bucket = bucketOn(chargesBeforeReadsValkey)
            })

            it.each([
                {
                    name: 'charges each cc and bcc copy',
                    cc: 'a@example.com, b@example.com',
                    bcc: 'c@example.com',
                    isTest: false,
                    delivered: { cc: ['a@example.com', 'b@example.com'], bcc: ['c@example.com'] },
                    left: 7,
                },
                {
                    name: 'charges nothing for a send to one recipient',
                    cc: undefined,
                    bcc: undefined,
                    isTest: false,
                    delivered: { cc: undefined, bcc: undefined },
                    left: 10,
                },
                {
                    name: 'charges no copy that the suppression list removed',
                    cc: 'bounced@example.com, a@example.com',
                    bcc: undefined,
                    isTest: false,
                    delivered: { cc: ['a@example.com'], bcc: undefined },
                    left: 9,
                },
                {
                    name: 'charges nothing for a test send',
                    cc: 'a@example.com',
                    bcc: 'b@example.com',
                    isTest: true,
                    delivered: { cc: ['a@example.com'], bcc: ['b@example.com'] },
                    left: 10,
                },
            ])('$name', async ({ cc, bcc, isTest, delivered, left }) => {
                await new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv()).recordHardBounces(
                    team.id,
                    ['bounced@example.com']
                )
                invocation.queueParameters = createEmailParams({ from: { integrationId: 1 }, cc, bcc })
                const chargedBefore = await metricValue('cdp_email_ses_copy_tokens_total', { outcome: 'charged' })

                const result = await createService({}, { sesCopyBucket: bucket }).executeSendEmail(invocation, isTest)

                expect(result.error).toBeUndefined()
                expect(ses.sent.map((message) => ({ cc: message.cc, bcc: message.bcc }))).toEqual([delivered])
                expect(await tokensLeft()).toBe(left)
                expect(await metricValue('cdp_email_ses_copy_tokens_total', { outcome: 'charged' })).toBe(
                    chargedBefore + 10 - left
                )
            })

            const copies = (count: number): string =>
                Array.from({ length: count }, (_, copy) => `copy-${copy}@example.com`).join(', ')

            const sesAnswers = (fault: FakeSesFault) => (): void => ses.failWith(fault)

            it.each<[string, (sender: EmailService) => void, string, number]>([
                [
                    'SES refuses the send',
                    sesAnswers({ status: 400, type: 'MessageRejected', message: 'Rejected' }),
                    copies(2),
                    60,
                ],
                [
                    'SES throttles the send',
                    sesAnswers({ status: 429, type: 'ThrottlingException', message: 'Rate exceeded' }),
                    copies(2),
                    60,
                ],
                [
                    'the request never leaves the worker',
                    (sender) =>
                        (sender.sesTransport = sesTransportFor({ endpoint: ENDPOINT_THAT_REFUSES_CONNECTIONS })),
                    copies(2),
                    60,
                ],
                [
                    'the connection drops after SES accepted the send',
                    sesAnswers('accept-then-drop-connection'),
                    copies(2),
                    58,
                ],
                [
                    'the connection drops on a send to as many recipients as SES takes',
                    sesAnswers('drop-connection'),
                    copies(49),
                    11,
                ],
                [
                    'the connection drops on a send to more recipients than SES takes',
                    sesAnswers('drop-connection'),
                    copies(50),
                    60,
                ],
            ])('charges the copies only when SES may have sent them: %s', async (_name, arrange, cc, leftOfSixty) => {
                const sender = createService({}, { sesCopyBucket: bucket })
                arrange(sender)
                invocation.queueParameters = createEmailParams({ from: { integrationId: 1 }, cc })

                await sender.executeSendEmail(invocation)

                expect(await tokensLeft(60)).toBe(leftOfSixty)
            })

            it('sends at once from an empty bucket and leaves the copies as debt that a capacity raise only repays', async () => {
                await tokensLeft()
                invocation.queueParameters = createEmailParams({
                    from: { integrationId: 1 },
                    cc: 'a@example.com',
                    bcc: 'b@example.com',
                })

                const result = await createService({}, { sesCopyBucket: bucket }).executeSendEmail(invocation)

                expect(result.finished).toBe(true)
                expect(deliveredTo(ses, 'test@example.com')).toHaveLength(1)
                expect(await tokensLeft(12)).toBe(0)
            })

            it('counts the copies without charging them when no bucket is configured', async () => {
                const before = await metricValue('cdp_email_ses_copy_tokens_total', { outcome: 'shadow' })
                invocation.queueParameters = createEmailParams({ from: { integrationId: 1 }, cc: 'a@example.com' })

                await createService().executeSendEmail(invocation)

                expect(await metricValue('cdp_email_ses_copy_tokens_total', { outcome: 'shadow' })).toBe(before + 1)
            })

            it('finishes the send while the charge waits on Valkey, and counts an error when Valkey fails', async () => {
                const before = await metricValue('cdp_email_ses_copy_tokens_total', { outcome: 'error' })
                let failValkey: (error: Error) => void = () => {}
                const heldValkey: RedisV2 = {
                    useClient: () => new Promise((_, reject) => (failValkey = reject)),
                    usePipeline: () => new Promise((_, reject) => (failValkey = reject)),
                }
                const sender = createService({}, { sesCopyBucket: bucketOn(heldValkey) })
                invocation.queueParameters = createEmailParams({ from: { integrationId: 1 }, cc: 'a@example.com' })

                const result = await sender.executeSendEmail(invocation)

                expect(result.error).toBeUndefined()
                expect(deliveredTo(ses, 'test@example.com')).toHaveLength(1)
                expect(await metricValue('cdp_email_ses_copy_tokens_total', { outcome: 'error' })).toBe(before)
                failValkey(new Error('connection lost'))
                await new Promise((resolve) => setImmediate(resolve))
                expect(await metricValue('cdp_email_ses_copy_tokens_total', { outcome: 'error' })).toBe(before + 1)
            })
        })

        describe('delivery record', () => {
            const SCHEMA = `email_delivery_record_test_${randomUUID().replace(/-/g, '')}`
            const CYCLOTRON_URL = getDefaultCdpConfig().CYCLOTRON_NODE_DATABASE_URL
            const poolOn = (schema: string): Pool =>
                new Pool({
                    connectionString: `${CYCLOTRON_URL}?options=${encodeURIComponent(`-c search_path=${schema}`)}`,
                    connectionTimeoutMillis: 1_000,
                })
            let cyclotron: Pool
            let pools: Pool[] = []

            beforeAll(async () => {
                cyclotron = poolOn(SCHEMA)
                await cyclotron.query(`CREATE SCHEMA ${SCHEMA}`)
                for (const table of ['cyclotron_jobs', 'cyclotron_idempotency_keys']) {
                    await cyclotron.query(`CREATE TABLE ${table} (LIKE public.${table} INCLUDING ALL)`)
                }
                await cyclotron.query(
                    readFileSync(
                        join(
                            __dirname,
                            '../../../../../rust/cyclotron-node-migrations/20261204000001_add_email_deliveries.sql'
                        ),
                        'utf8'
                    )
                )
            })

            beforeEach(() => {
                invocation.id = new UUIDT().toString()
            })

            afterEach(async () => {
                await Promise.all(pools.map((pool) => pool.end()))
                pools = []
            })

            afterAll(async () => {
                await cyclotron.query(`DROP SCHEMA ${SCHEMA} CASCADE`)
                await cyclotron.end()
            })

            const deliveryOn = (schema = SCHEMA): MessageDelivery => {
                const pool = poolOn(schema)
                pools.push(pool)
                return new MessageDelivery({ pool })
            }

            const recording = (mode: 'shadow' | 'enforce', schema = SCHEMA): EmailService =>
                createService(
                    mode === 'shadow' ? { deliveryShadowTeams: `${team.id}` } : { deliveryEnforceTeams: '*' },
                    {},
                    { messageDelivery: deliveryOn(schema) }
                )

            const rowOf = async (
                sent: CyclotronJobInvocationHogFunction
            ): Promise<{ state: string; attempt_token: string; provider_message_id: string | null } | undefined> =>
                (
                    await cyclotron.query(
                        'SELECT state, attempt_token, provider_message_id FROM cyclotron_email_deliveries WHERE message_id = $1',
                        [deliveryKeyOf(sent, sent.queueParameters as CyclotronInvocationQueueParametersEmailType)]
                    )
                ).rows[0]

            const insertRow = (
                state: string,
                deadline: string,
                providerMessageId: string | null = null
            ): Promise<unknown> =>
                cyclotron.query(
                    `INSERT INTO cyclotron_email_deliveries
                     (message_id, team_id, attempt_token, state, attempts, attempt_started_at, deadline_at, expires_at, provider_message_id)
                     VALUES ($1, $2, $3, $4, 1, NOW(), ${deadline}, NOW() + interval '1 day', $5)`,
                    [
                        deliveryKeyOf(
                            invocation,
                            invocation.queueParameters as CyclotronInvocationQueueParametersEmailType
                        ),
                        team.id,
                        randomUUID(),
                        state,
                        providerMessageId,
                    ]
                )

            const fenceCount = (mode: string, result: string): Promise<number> =>
                metricValue('cdp_email_delivery_fence_total', { mode, result })

            it('sends once with the attempt token SES reports back, and answers a retry from the record', async () => {
                const sender = recording('enforce')

                const first = await sender.executeSendEmail(invocation)
                const retry = await sender.executeSendEmail(invocation)

                const { ph_msg, ph_dlv, ph_tok } = ses.sent[0].tags
                const rows = (
                    await cyclotron.query(
                        'SELECT state, attempt_token FROM cyclotron_email_deliveries WHERE message_id = $1',
                        [ph_dlv]
                    )
                ).rows
                expect({
                    first: [first.finished, first.error],
                    retry: [retry.finished, retry.error, retry.metrics.map((metric) => metric.metric_name)],
                    sent: ses.sent.length,
                    ph_msg,
                    rows,
                }).toEqual({
                    first: [true, undefined],
                    retry: [true, undefined, ['email_sent']],
                    sent: 1,
                    ph_msg: invocation.id,
                    rows: [{ state: 'sent', attempt_token: ph_tok }],
                })
            })

            it.each<[string, (sent: CyclotronJobInvocationHogFunction) => void, FakeSesFault | null, number]>([
                [
                    'the next email step of a transactional run',
                    (sent) => {
                        sent.state.actionId = 'email-2'
                        sent.state.actionStepCount = 2
                    },
                    null,
                    2,
                ],
                [
                    'a rerun of an email that SES refused',
                    (sent) => {
                        sent.state.rerunAttempts = 1
                    },
                    { status: 400, type: 'MessageRejected', message: 'Rejected' },
                    1,
                ],
                [
                    'the second email that one Hog program sends',
                    (sent) => {
                        sent.state.vmState = { ...sent.state.vmState, asyncSteps: 2 } as VMState
                    },
                    null,
                    2,
                ],
                [
                    'another email that a rerun reaches at the same async step',
                    (sent) => {
                        sent.state.rerunAttempts = 1
                        sent.queueParameters = {
                            ...(sent.queueParameters as CyclotronInvocationQueueParametersEmailType),
                            subject: 'Another email',
                        }
                    },
                    null,
                    2,
                ],
                [
                    'another email that a rerun reaches at the same async step with only a new reply-to address',
                    (sent) => {
                        sent.state.rerunAttempts = 1
                        sent.queueParameters = {
                            ...(sent.queueParameters as CyclotronInvocationQueueParametersEmailType),
                            replyTo: 'support@example.com',
                        }
                    },
                    null,
                    2,
                ],
                [
                    'another email that a rerun reaches at the same async step with only an indented text body',
                    (sent) => {
                        sent.state.rerunAttempts = 1
                        const email = sent.queueParameters as CyclotronInvocationQueueParametersEmailType
                        sent.queueParameters = { ...email, text: `    ${email.text ?? ''}` }
                    },
                    null,
                    2,
                ],
            ])('sends %s', async (_, nextSend, firstFault, accepted) => {
                invocation.state.globals.event.event = TRANSACTIONAL_EMAIL_EVENT
                invocation.state.actionId = 'email-1'
                invocation.state.actionStepCount = 1
                if (firstFault) {
                    ses.failOnce(firstFault)
                }
                const sender = recording('enforce')

                await sender.executeSendEmail(invocation)
                nextSend(invocation)
                const next = await sender.executeSendEmail(invocation)

                expect({ finished: next.finished, error: next.error, accepted: ses.sent.length }).toEqual({
                    finished: true,
                    error: undefined,
                    accepted,
                })
            })

            const mayHaveSent = 'SES may have sent this email on an earlier attempt, so it is not sent again'
            it.each<[string, boolean, FakeSesFault | null, string | undefined]>([
                ['an email SES accepted', false, null, undefined],
                [
                    'an email SES may have sent',
                    false,
                    { acceptedThen: { status: 500, type: 'InternalFailure', message: 'Internal failure' } },
                    mayHaveSent,
                ],
                ['a workflow email step SES accepted', true, null, undefined],
                [
                    'a workflow email step SES may have sent',
                    true,
                    { acceptedThen: { status: 500, type: 'InternalFailure', message: 'Internal failure' } },
                    mayHaveSent,
                ],
            ])('does not send again when a rerun recovers %s', async (_, workflowStep, firstFault, error) => {
                if (workflowStep) {
                    invocation.state.actionId = 'email-1'
                    invocation.state.actionStepCount = 1
                }
                if (firstFault) {
                    ses.failOnce(firstFault)
                }
                const sender = recording('enforce')

                await sender.executeSendEmail(invocation)
                invocation.state.rerunAttempts = 1
                const recovered = await sender.executeSendEmail(invocation)

                expect({ finished: recovered.finished, error: recovered.error, sent: ses.sent.length }).toEqual({
                    finished: true,
                    error,
                    sent: 1,
                })
            })

            it('does not send again when an enforce rerun recovers a shadow email SES refused on a retry after it may have sent it', async () => {
                ses.failInTurn(
                    { acceptedThen: { status: 500, type: 'InternalFailure', message: 'Internal failure' } },
                    { status: 400, type: 'MessageRejected', message: 'Rejected' }
                )
                const retryToken = (count: number) => ({ getRetryCount: () => count, getRetryDelay: () => 0 })
                const shadowSender = createService(
                    { deliveryShadowTeams: `${team.id}`, sesOneAttemptTeams: '' },
                    {},
                    { messageDelivery: deliveryOn() }
                )
                shadowSender.sesTransport = sesTransportFor(ses, {
                    retryStrategy: {
                        acquireInitialRetryToken: () => Promise.resolve(retryToken(0)),
                        refreshRetryTokenForRetry: (token) =>
                            token.getRetryCount() < 1
                                ? Promise.resolve(retryToken(1))
                                : Promise.reject(new Error('no retries left')),
                        recordSuccess: () => {},
                    },
                })
                const shadow = await shadowSender.executeSendEmail(invocation)
                ses.failWith(null)
                invocation.state.rerunAttempts = 1
                const recovered = await recording('enforce').executeSendEmail(invocation)

                expect({
                    shadow: shadow.error,
                    recovered: recovered.error,
                    sent: ses.sent.length,
                    row: (await rowOf(invocation))?.state,
                }).toEqual({
                    shadow: expect.stringContaining('Rejected'),
                    recovered: mayHaveSent,
                    sent: 1,
                    row: 'unknown',
                })
            })

            it('fails without a resend when an earlier attempt may have sent the email', async () => {
                ses.failOnce({ acceptedThen: { status: 500, type: 'InternalFailure', message: 'Internal failure' } })
                const sender = recording('enforce')

                await sender.executeSendEmail(invocation)
                const retry = await sender.executeSendEmail(invocation)

                expect({ finished: retry.finished, error: retry.error, sent: ses.sent.length }).toEqual({
                    finished: true,
                    error: 'SES may have sent this email on an earlier attempt, so it is not sent again',
                    sent: 1,
                })
            })

            it('carries a throttled attempt it could not record to its retry, which sends the email', async () => {
                ses.failOnce({ status: 429, type: 'TooManyRequestsException', message: 'Too many requests' })
                const sender = recording('enforce')
                await cyclotron.query(`CREATE FUNCTION refuse_settle() RETURNS trigger LANGUAGE plpgsql AS $$
                    BEGIN RAISE EXCEPTION 'settle refused by the test'; END $$`)
                await cyclotron.query(`CREATE TRIGGER refuse_settle BEFORE UPDATE ON cyclotron_email_deliveries
                    FOR EACH ROW WHEN (NEW.state = 'not_sent') EXECUTE FUNCTION refuse_settle()`)

                let throttled: CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction>
                try {
                    throttled = await sender.executeSendEmail(invocation)
                } finally {
                    await cyclotron.query('DROP TRIGGER refuse_settle ON cyclotron_email_deliveries')
                    await cyclotron.query('DROP FUNCTION refuse_settle()')
                }
                const unsettled = (await rowOf(invocation))?.state
                const retry = await sender.executeSendEmail(throttled.invocation)

                expect({
                    throttled: throttled.finished,
                    retry: [retry.finished, retry.error],
                    sent: ses.sent.length,
                    rows: [unsettled, (await rowOf(invocation))?.state],
                }).toEqual({ throttled: false, retry: [true, undefined], sent: 1, rows: ['attempt_started', 'sent'] })
            })

            it('waits for another attempt that still runs, without a send', async () => {
                await insertRow('attempt_started', `NOW() + interval '1 hour'`)
                const before = await fenceCount('enforce', 'in_flight')

                const result = await recording('enforce').executeSendEmail(invocation)

                expect({
                    finished: result.finished,
                    later: result.invocation.queueScheduledAt!.toMillis() > Date.now() + 59 * 60 * 1000,
                    metrics: result.metrics,
                    sent: ses.sent.length,
                    counted: (await fenceCount('enforce', 'in_flight')) - before,
                }).toEqual({ finished: false, later: true, metrics: [], sent: 0, counted: 1 })
            })

            it('stops without a send once a held email runs out of retries', async () => {
                await insertRow('attempt_started', `NOW() + interval '1 hour'`)
                const sender = recording('enforce')

                let result = await sender.executeSendEmail(invocation)
                let runs = 1
                while (!result.finished && runs < 20) {
                    result = await sender.executeSendEmail(result.invocation)
                    runs++
                }

                expect({ finished: result.finished, error: result.error, runs, sent: ses.sent.length }).toEqual({
                    finished: true,
                    error: 'Another attempt of this email is still running, and it ran out of retries, so it was not sent',
                    runs: 11,
                    sent: 0,
                })
            })

            const noticeOf = (sent: FakeSesMessage): SesDeliveryNotice | null =>
                parseSesDeliveryNotice(
                    {
                        eventType: 'Send',
                        mail: {
                            messageId: sent.messageId,
                            timestamp: new Date().toISOString(),
                            tags: Object.fromEntries(Object.entries(sent.tags).map(([name, value]) => [name, [value]])),
                        },
                    } as unknown as SesEventRecord,
                    `${team.id}`
                )

            it('reports what SES answered in shadow mode, even when the notice of its send reconciled the record first', async () => {
                const sesFailure = {
                    acceptedThen: { status: 500, type: 'InternalFailure', message: 'Internal failure' },
                }
                ses.failOnce(sesFailure)
                const unfenced = await createService().executeSendEmail(invocation)
                ses.failOnce(sesFailure)
                const notices = deliveryOn()
                const pool = poolOn(SCHEMA)
                pools.push(pool)
                const query = pool.query.bind(pool) as (config: QueryConfig) => Promise<unknown>
                let notice: SesDeliveryNotice | null = null
                Object.assign(pool, {
                    query: async (config: QueryConfig): Promise<unknown> => {
                        if (config.text.includes('SET state = $3') && !notice) {
                            notice = noticeOf(ses.sent.at(-1)!)
                            await notices.reconcileSesNotice(notice!)
                        }
                        return query(config)
                    },
                })

                const shadowed = await createService(
                    { deliveryShadowTeams: `${team.id}` },
                    {},
                    { messageDelivery: new MessageDelivery({ pool }) }
                ).executeSendEmail(invocation)

                expect([shadowed.finished, shadowed.error]).toEqual([unfenced.finished, unfenced.error])
                expect(shadowed.error).toBeDefined()
                expect((await rowOf(invocation))?.provider_message_id).toBe(ses.sent.at(-1)!.messageId)
            })

            it('sends a shadow email with files straight to SES without a delivery record, and counts it', async () => {
                const bucket = await BucketProxy.start()
                try {
                    const pdf = await uploadAttachment(team.id, {
                        filename: 'report.pdf',
                        contentType: 'application/pdf',
                    })
                    invocation.queueParameters = createEmailParams({
                        from: { integrationId: 1 },
                        to: { email: `${randomUUID()}@example.com`, name: 'Test User' },
                        attachments: [pdf.metadata],
                    })
                    const sender = createService(
                        { deliveryShadowTeams: `${team.id}` },
                        {},
                        { attachmentStore: bucket.store(), messageDelivery: deliveryOn() }
                    )
                    const before = await fenceCount('shadow', 'skipped_files')
                    const admission = new InFlightRegistry({
                        budgetBytes: Number.MAX_SAFE_INTEGER,
                        heapLimitBytes: Number.MAX_SAFE_INTEGER,
                        maxInFlight: 1,
                    }).tryStart([pdf.metadata], () => sender.executeSendEmail(invocation))

                    const result = await (admission as Extract<typeof admission, { started: unknown }>).started

                    expect({
                        error: result.error,
                        files: ses.sent.map((sent) => sent.attachments.map((file) => file.filename)),
                        token: ses.sent[0]?.tags.ph_tok,
                        row: await rowOf(invocation),
                        counted: (await fenceCount('shadow', 'skipped_files')) - before,
                    }).toEqual({
                        error: undefined,
                        files: [['report.pdf']],
                        token: undefined,
                        row: undefined,
                        counted: 1,
                    })
                } finally {
                    await bucket.close()
                }
            })

            it.each<[string, () => Promise<unknown>, string]>([
                ['a duplicate of a sent email', () => insertRow('sent', 'NOW()', 'ses-earlier'), 'already_sent'],
                ['an unreachable record', () => Promise.resolve(), 'claim_failed'],
            ])('sends as before in shadow mode for %s, and counts it', async (_, setUp, counted) => {
                await setUp()
                const before = await fenceCount('shadow', counted)

                const result = await recording(
                    'shadow',
                    counted === 'claim_failed' ? `missing_${SCHEMA}` : SCHEMA
                ).executeSendEmail(invocation)

                expect({
                    finished: result.finished,
                    error: result.error,
                    sent: ses.sent.length,
                    token: ses.sent[0]?.tags.ph_tok,
                    counted: (await fenceCount('shadow', counted)) - before,
                }).toEqual({ finished: true, error: undefined, sent: 1, token: undefined, counted: 1 })
            })

            it('sends an editor test send without a record', async () => {
                const result = await recording('enforce').executeSendEmail(invocation, true)

                expect({ error: result.error, sent: ses.sent.length, row: await rowOf(invocation) }).toEqual({
                    error: undefined,
                    sent: 1,
                    row: undefined,
                })
            })

            it.each<[string, Partial<EmailServiceConfig>, boolean, RegExp]>([
                ['a team list entry that is not a team id', { deliveryEnforceTeams: '2,abc' }, true, /"abc"/],
                ['a team list without a record', { deliveryShadowTeams: '2' }, false, /no email delivery record/],
            ])('refuses to start with %s', (_, config, withRecord, reason) => {
                expect(() =>
                    createService(config, {}, { messageDelivery: withRecord ? deliveryOn() : undefined })
                ).toThrow(reason)
            })
        })

        describe('team sending budget', () => {
            let limiter: RateLimiterService

            beforeEach(() => {
                limiter = createRateLimiter('team-email-budget-test')
            })

            const budgetedService = (mode: 'shadow' | 'enforce', dailyCap: number): EmailService =>
                createService(
                    { teamEmailCapMode: mode, teamEmailTierDailyCaps: [dailyCap] },
                    { teamEmailRateLimiter: limiter, workflowEmailRateLimiter: limiter }
                )

            it('shadow mode charges its sends to the budget that enforce mode reads', async () => {
                await budgetedService('shadow', 3).executeSendEmail(invocation)

                expect(await sendsLeftInTheTeamBudget(budgetedService('enforce', 3))).toBe(2)
            })

            it('shadow mode sends past an empty budget', async () => {
                expect(await sendsLeftInTheTeamBudget(budgetedService('enforce', 2))).toBe(2)

                const result = await budgetedService('shadow', 2).executeSendEmail(invocation)

                expect(result.error).toBeUndefined()
                expect(result.finished).toBe(true)
                expect(deliveredTo(ses, 'test@example.com')).toHaveLength(1)
            })

            it.each([
                { name: 'charges every to, cc and bcc copy', dailyCap: 4, left: 1 },
                { name: 'charges the whole budget, and sends, when the copies outnumber it', dailyCap: 2, left: 0 },
            ])('$name', async ({ dailyCap, left }) => {
                invocation.queueParameters = createEmailParams({ cc: 'cc@example.com', bcc: 'bcc@example.com' })
                const sender = budgetedService('enforce', dailyCap)

                const result = await sender.executeSendEmail(invocation)

                expect(result.error).toBeUndefined()
                expect(result.finished).toBe(true)
                expect(deliveredTo(ses, 'test@example.com')).toHaveLength(1)
                expect(await sendsLeftInTheTeamBudget(sender)).toBe(left)
            })

            const setSuspendedAt = async (suspendedAt: 'now()' | 'NULL'): Promise<void> => {
                await hub.postgres.query(
                    PostgresUse.COMMON_WRITE,
                    `INSERT INTO workflows_teamworkflowsconfig
                        (team_id, capture_workflows_engagement_events, email_tracking_consent_mode,
                         email_sending_suspended_at, email_sending_suspension_reason)
                     VALUES ($1, false, 'off', ${suspendedAt}, 'testing the budget')
                     ON CONFLICT (team_id) DO UPDATE SET email_sending_suspended_at = ${suspendedAt}`,
                    [team.id],
                    'test-set-email-sending-suspension'
                )
            }

            it.each<{
                gate: string
                skipMetric: string
                hold: () => Promise<void> | void
                release: () => Promise<void> | void
            }>([
                {
                    gate: 'team suspension',
                    skipMetric: 'email_suspended',
                    hold: () => setSuspendedAt('now()'),
                    release: () => setSuspendedAt('NULL'),
                },
                {
                    gate: 'workflow pause',
                    skipMetric: 'email_paused',
                    hold: () => {
                        invocation.hogFunction.metadata!.email_sending_paused_at = '2026-01-01T00:00:00Z'
                    },
                    release: () => {
                        delete invocation.hogFunction.metadata!.email_sending_paused_at
                    },
                },
                {
                    gate: 'suppression list',
                    skipMetric: 'email_suppressed',
                    hold: () =>
                        new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv()).recordHardBounces(
                            team.id,
                            ['test@example.com']
                        ),
                    release: () => {
                        invocation.queueParameters = createEmailParams({
                            to: { email: 'deliverable@example.com', name: 'Deliverable' },
                        })
                    },
                },
            ])(
                'a send the $gate skips spends neither the workflow pacing nor the team budget',
                async ({ skipMetric, hold, release }) => {
                    invocation.hogFunction.metadata = { email_sending_rate_limit: { count: 1, period: 'hour' } }
                    await hold()

                    const skipped = await budgetedService('enforce', 2).executeSendEmail(invocation)
                    await release()
                    const sender = budgetedService('enforce', 2)
                    const sent = await sender.executeSendEmail(invocation)

                    expect(skipped.error).toBeUndefined()
                    expect(skipped.metrics.map((metric) => metric.metric_name)).toEqual([skipMetric])
                    expect(sent.error).toBeUndefined()
                    expect(sent.finished).toBe(true)
                    expect(ses.sent).toHaveLength(1)
                    expect(await sendsLeftInTheTeamBudget(sender)).toBe(1)
                }
            )
        })
    })
    describe('native email sending with maildev', () => {
        let invocation: CyclotronJobInvocationHogFunction
        const mailDevAPI = new MailDevAPI()
        beforeEach(async () => {
            const actualFetch = jest.requireActual('~/common/utils/request').fetch as jest.Mock
            mockFetch.mockImplementation((...args: any[]): Promise<any> => {
                return actualFetch(...args) as any
            })
            await insertIntegration(hub.postgres, team.id, {
                id: getIntegrationId(1),
                kind: 'email',
                config: {
                    email: 'test@posthog.com',
                    name: 'Test User',
                    domain: 'posthog.com',
                    verified: true,
                    provider: 'maildev',
                },
            })
            invocation = createExampleInvocation({ team_id: team.id, id: 'function-1' })
            invocation.id = 'invocation-1'
            invocation.state.vmState = {
                stack: [],
            } as any
            invocation.queueParameters = createEmailParams({ from: { integrationId: 1 } })
            await mailDevAPI.clearEmails()
        })
        it('should send html-only content with a text part made from the html', async () => {
            invocation.queueParameters = createEmailParams({ html: '<p>Your code is <b>482913</b></p>', text: '' })
            const result = await createService({ textPartTeams: String(team.id) }).executeSendEmail(invocation)
            expect(result.error).toBeUndefined()
            await waitForExpect(async () => expect(mailDevAPI.getEmails()).resolves.toHaveLength(1))
            const [email] = await mailDevAPI.getEmails()
            expect(email.text).toBe('Your code is 482913')
        })
        it.each([
            ['a plain recipient name', 'Test User'],
            ['a non-ASCII recipient name', 'Café "Müller"'],
        ])('should send an email to %s', async (_desc, recipientName) => {
            invocation.queueParameters = createEmailParams({
                to: { email: 'test@example.com', name: recipientName },
            })
            const result = await service.executeSendEmail(invocation)
            expect(result.error).toBeUndefined()
            await waitForExpect(async () => expect(mailDevAPI.getEmails()).resolves.toHaveLength(1))
            const emails = await mailDevAPI.getEmails()
            expect(emails).toHaveLength(1)
            expect(emails[0]).toMatchObject({
                from: [{ address: 'test@posthog.com', name: 'Test User' }],
                html: 'Test HTML',
                subject: 'Test Subject',
                text: 'Test Text',
                to: [{ address: 'test@example.com', name: recipientName }],
            })
        })
        it('should include tracking code in the email with distinct_id', async () => {
            invocation.queueParameters = createEmailParams({
                html: '<body>Hi! <a href="https://example.com">Click me</a></body>',
            })
            await service.executeSendEmail(invocation)
            await waitForExpect(async () => expect(mailDevAPI.getEmails()).resolves.toHaveLength(1))
            const emails = await mailDevAPI.getEmails()
            expect(emails).toHaveLength(1)
            // ph_id may be unsigned (base64url only) or signed (base64url + `.` + signature) depending on
            // ENCRYPTION_SALT_KEYS. Match the structure, not the exact value.
            expect(emails[0].html).toMatch(
                /^<body>Hi! <a href="http:\/\/localhost:8010\/public\/m\/redirect\?ph_id=[A-Za-z0-9._-]+&ph_sig=[A-Za-z0-9_-]+&target=https%3A%2F%2Fexample\.com">Click me<\/a><img src="http:\/\/localhost:8010\/public\/m\/pixel\?ph_id=[A-Za-z0-9._-]+" style="display: none;" \/><\/body>$/
            )
        })
        it.each([
            {
                case: 'keeps the defaults',
                sensitive: true,
                tracking: { captureEngagement: true },
                links: ['https://example.com/a', 'https://example.com/b'],
                pixel: true,
            },
            {
                case: 'turns clicks off',
                sensitive: true,
                tracking: { captureEngagement: true, clicks: false },
                links: ['https://example.com/a', 'https://example.com/b'],
                pixel: true,
            },
            {
                case: 'turns opens off',
                sensitive: true,
                tracking: { captureEngagement: true, opens: false },
                links: ['https://example.com/a', 'https://example.com/b'],
                pixel: false,
            },
            {
                case: 'turns clicks on',
                sensitive: true,
                tracking: { captureEngagement: true, clicks: true },
                links: ['tracked https://example.com/a', 'https://example.com/b'],
                pixel: true,
            },
            {
                case: 'turns opens off and clicks on',
                sensitive: true,
                tracking: { captureEngagement: true, opens: false, clicks: true },
                links: ['https://example.com/a', 'https://example.com/b'],
                pixel: false,
            },
            {
                case: "keeps the defaults on a template's workflow that isn't sensitive",
                sensitive: false,
                tracking: { captureEngagement: true },
                links: ['tracked https://example.com/a', 'https://example.com/b'],
                pixel: true,
            },
            {
                case: "turns clicks on, on a template's workflow that isn't sensitive",
                sensitive: false,
                tracking: { captureEngagement: true, clicks: true },
                links: ['tracked https://example.com/a', 'https://example.com/b'],
                pixel: true,
            },
        ] as const)('delivers a code send that $case', async ({ sensitive, tracking, links, pixel }) => {
            invocation.hogFunction.metadata = { message_category_type: 'transactional', sensitive }
            invocation.queueParameters = createEmailParams({
                html: '<body><a href="https://example.com/a">a</a><a href="https://example.com/b" data-ph-no-track>b</a></body>',
            })
            invocation.state.send = { tracking }

            const result = await service.executeSendEmail(invocation)

            expect(result.error).toBeUndefined()
            await waitForExpect(async () => expect(mailDevAPI.getEmails()).resolves.toHaveLength(1))
            const [email] = await mailDevAPI.getEmails()
            const cdpApp = setupExpressApp()
            cdpApp.use(
                '/',
                new CdpApi(hub, createCdpConsumerDeps(hub), {
                    hogQueue: createMockJobQueue(),
                    hogflowQueue: createMockJobQueue(),
                }).router()
            )
            const server = cdpApp.listen(0, () => {})
            try {
                const delivered = await Promise.all(
                    [...email.html.matchAll(/<a href="([^"]*)"/g)].map(async ([, href]) => {
                        const { pathname, search } = new URL(href)
                        if (pathname !== '/public/m/redirect') {
                            return href
                        }
                        const clicked = await supertest(cdpApp).get(`${pathname}${search}`)
                        return clicked.status === 302 ? `tracked ${clicked.headers.location}` : `unusable ${href}`
                    })
                )
                expect(delivered).toEqual(links)
            } finally {
                server.close()
            }
            expect(email.html.includes('/public/m/pixel')).toBe(pixel)
        })
    })
    describe('native email sending through SES tracking', () => {
        const fakeSes = new TrackingFakeSes({
            'posthog-messaging': { opens: true, clicks: true },
            'posthog-messaging-untracked': { opens: false, clicks: false },
        })
        const savedCredentials = { id: process.env.AWS_ACCESS_KEY_ID, secret: process.env.AWS_SECRET_ACCESS_KEY }
        let sesEndpoint: string
        let invocation: CyclotronJobInvocationHogFunction

        beforeAll(async () => {
            process.env.AWS_ACCESS_KEY_ID = 'fake-ses-key'
            process.env.AWS_SECRET_ACCESS_KEY = 'fake-ses-secret'
            sesEndpoint = await fakeSes.start()
        })
        afterAll(async () => {
            await fakeSes.stop()
            for (const [name, value] of [
                ['AWS_ACCESS_KEY_ID', savedCredentials.id],
                ['AWS_SECRET_ACCESS_KEY', savedCredentials.secret],
            ] as const) {
                if (value === undefined) {
                    delete process.env[name]
                } else {
                    process.env[name] = value
                }
            }
        })
        beforeEach(async () => {
            fakeSes.deliveries.length = 0
            fakeSes.opened = 0
            fakeSes.clickEvents.length = 0
            service = createService({
                sesEndpoint,
                sesTrackedConfigurationSet: 'posthog-messaging',
                sesUntrackedConfigurationSet: 'posthog-messaging-untracked',
            })
            await insertIntegration(hub.postgres, team.id, {
                id: getIntegrationId(1),
                kind: 'email',
                config: {
                    email: 'test@posthog.com',
                    name: 'Test User',
                    domain: 'posthog.com',
                    verified: true,
                    provider: 'ses',
                },
            })
            invocation = createExampleInvocation({ team_id: team.id, id: 'function-1' })
            invocation.id = 'invocation-1'
            invocation.state.vmState = { stack: [] } as any
        })

        const untracked = ['https://example.com/a', 'https://example.com/b']
        const clicksTracked = ['tracked https://example.com/a', 'https://example.com/b']
        it.each<{
            case: string
            sensitive: boolean
            step?: { template_uuid?: string; template_key?: string; click_tracking_enabled?: boolean }
            send: { sensitive?: boolean; tracking?: { opens?: false; clicks?: boolean } } | undefined
            links: string[]
            opens: boolean
            subject: boolean
        }>([
            {
                case: "a code send that keeps the defaults on a template's workflow that isn't sensitive",
                sensitive: false,
                send: {},
                links: clicksTracked,
                opens: true,
                subject: true,
            },
            {
                case: 'a code send that turns clicks on',
                sensitive: false,
                send: { tracking: { clicks: true } },
                links: clicksTracked,
                opens: true,
                subject: true,
            },
            {
                case: "a code send that turns clicks off on a template's workflow that isn't sensitive",
                sensitive: false,
                send: { tracking: { clicks: false } },
                links: untracked,
                opens: true,
                subject: true,
            },
            {
                case: 'a sensitive code send that keeps the defaults',
                sensitive: true,
                send: {},
                links: untracked,
                opens: true,
                subject: false,
            },
            {
                case: 'a sensitive code send that turns clicks on',
                sensitive: true,
                send: { tracking: { clicks: true } },
                links: clicksTracked,
                opens: true,
                subject: false,
            },
            {
                case: 'a code send marked not sensitive on a key without a template',
                sensitive: true,
                step: { template_key: 'welcome' },
                send: { sensitive: false },
                links: clicksTracked,
                opens: true,
                subject: true,
            },
            {
                case: 'a code send marked not sensitive on a template that is',
                sensitive: true,
                step: { template_uuid: 'template-1' },
                send: { sensitive: false },
                links: untracked,
                opens: true,
                subject: false,
            },
            {
                case: "a code send marked sensitive on a template's workflow that isn't sensitive",
                sensitive: false,
                send: { sensitive: true },
                links: untracked,
                opens: true,
                subject: false,
            },
            {
                case: 'a code send marked sensitive on a non-sensitive template with clicks enabled',
                sensitive: false,
                step: { template_uuid: 'template-1', click_tracking_enabled: true },
                send: { sensitive: true },
                links: untracked,
                opens: true,
                subject: false,
            },
            {
                case: "a code send marked sensitive that turns clicks on, on a template's workflow that isn't sensitive",
                sensitive: false,
                send: { sensitive: true, tracking: { clicks: true } },
                links: clicksTracked,
                opens: true,
                subject: false,
            },
            {
                case: 'a code send marked not sensitive that turns opens off',
                sensitive: true,
                send: { sensitive: false, tracking: { opens: false } },
                links: untracked,
                opens: false,
                subject: true,
            },
            {
                case: 'a code send that turns opens off',
                sensitive: false,
                send: { tracking: { opens: false } },
                links: untracked,
                opens: false,
                subject: true,
            },
            {
                case: 'a template send',
                sensitive: false,
                send: undefined,
                links: clicksTracked,
                opens: true,
                subject: true,
            },
            {
                case: 'a non-sensitive template send that turns clicks off',
                sensitive: false,
                step: { template_uuid: 'template-1', click_tracking_enabled: false },
                send: undefined,
                links: untracked,
                opens: true,
                subject: true,
            },
            {
                case: 'a sensitive template send',
                sensitive: true,
                send: undefined,
                links: untracked,
                opens: true,
                subject: false,
            },
            {
                case: 'a sensitive template send that turns clicks on',
                sensitive: true,
                step: { template_uuid: 'template-1', click_tracking_enabled: true },
                send: undefined,
                links: clicksTracked,
                opens: true,
                subject: false,
            },
            {
                case: 'a sensitive template send that explicitly turns clicks off',
                sensitive: true,
                step: { template_uuid: 'template-1', click_tracking_enabled: false },
                send: undefined,
                links: untracked,
                opens: true,
                subject: false,
            },
            {
                case: 'a code send on a sensitive template with clicks enabled that keeps defaults',
                sensitive: true,
                step: { template_uuid: 'template-1', click_tracking_enabled: true },
                send: {},
                links: clicksTracked,
                opens: true,
                subject: false,
            },
            {
                case: 'a code send on a sensitive template with clicks enabled that turns clicks off',
                sensitive: true,
                step: { template_uuid: 'template-1', click_tracking_enabled: true },
                send: { tracking: { clicks: false } },
                links: untracked,
                opens: true,
                subject: false,
            },
            {
                case: 'a sensitive code send that turns clicks off',
                sensitive: true,
                send: { tracking: { clicks: false } },
                links: untracked,
                opens: true,
                subject: false,
            },
        ])(
            'delivers $case with the links and opens SES tracks',
            async ({ sensitive, step, send, links, opens, subject }) => {
                await hub.postgres.query(
                    PostgresUse.COMMON_WRITE,
                    `INSERT INTO workflows_teamworkflowsconfig
                        (team_id, capture_workflows_engagement_events, email_tracking_consent_mode,
                         email_sending_suspension_reason, ses_tenant_sending_status, email_sending_tier)
                     VALUES ($1, true, 'off', '', '', 0)`,
                    [team.id],
                    'test-set-engagement-capture'
                )
                invocation.hogFunction.metadata = { message_category_type: 'transactional', sensitive, ...step }
                invocation.queueParameters = createEmailParams({
                    from: { integrationId: 1 },
                    html: '<body><a href="https://example.com/a">a</a><a href="https://example.com/b" data-ph-no-track>b</a></body>',
                })
                invocation.state.send = send && { ...send, tracking: { captureEngagement: true, ...send.tracking } }

                const result = await service.executeSendEmail(invocation)

                expect(result.error).toBeUndefined()
                expect(fakeSes.deliveries).toHaveLength(1)
                const [{ html }] = fakeSes.deliveries
                const delivered = await Promise.all(
                    [...html.matchAll(/<a\b[^>]*\bhref="([^"]*)"/g)].map(async ([, href]) => {
                        if (!href.startsWith(sesEndpoint)) {
                            return href
                        }
                        const clicked = await supertest(sesEndpoint).get(new URL(href).pathname)
                        return clicked.status === 302 ? `tracked ${clicked.headers.location}` : `unusable ${href}`
                    })
                )
                const images = [...html.matchAll(/<img\b[^>]*\bsrc="([^"]*)"/g)].map(([, src]) => src)
                for (const src of images) {
                    await supertest(sesEndpoint).get(new URL(src).pathname)
                }
                expect(delivered).toEqual(links)
                expect(fakeSes.opened).toBe(opens ? 1 : 0)
                expect(
                    result.capturedPostHogEvents
                        .filter(({ event }) => event === '$workflows_email_sent')
                        .map(({ properties }) => properties.$email_subject)
                ).toEqual([subject ? 'Test Subject' : undefined])
                const reported = await new SesWebhookHandler(
                    new EmailTrackingCodeSigner(hub.ENCRYPTION_SALT_KEYS, hub.CDP_EMAIL_TRACKING_URL)
                ).handleWebhook({ body: fakeSes.clickEvents, headers: {} })
                expect(
                    (reported.metrics ?? [])
                        .filter(({ metricName }) => metricName === 'email_link_clicked')
                        .map(({ properties }) => [properties?.$email_subject, properties?.$link_url])
                ).toEqual(
                    links
                        .filter((link) => link.startsWith('tracked '))
                        .map(() =>
                            subject ? ['Test Subject', 'https://example.com/a'] : [undefined, 'https://example.com']
                        )
                )
            }
        )

        it('keeps the trailing slash on an unquoted href when a sensitive send opts links out of click tracking', async () => {
            invocation.hogFunction.metadata = {
                message_category_type: 'transactional',
                sensitive: true,
                template_uuid: 'template-1',
            }
            invocation.queueParameters = createEmailParams({
                from: { integrationId: 1 },
                html: '<body><a ses:tags="campaign:reset" href=https://example.com/reset/token/>Reset</a></body>',
            })

            const result = await service.executeSendEmail(invocation)

            expect(result.error).toBeUndefined()
            expect(fakeSes.deliveries).toHaveLength(1)
            expect(fakeSes.deliveries[0].html).toContain('href=https://example.com/reset/token/')
            expect(fakeSes.deliveries[0].html).not.toContain(`${sesEndpoint}/L0/`)
        })
    })
    describe('native email sending with ses', () => {
        let invocation: CyclotronJobInvocationHogFunction
        const captureEngagementEvents = async (): Promise<void> => {
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                `INSERT INTO workflows_teamworkflowsconfig
                    (team_id, capture_workflows_engagement_events, email_tracking_consent_mode,
                     email_sending_suspension_reason, ses_tenant_sending_status, email_sending_tier)
                 VALUES ($1, true, 'off', '', '', 0)
                 ON CONFLICT (team_id) DO UPDATE SET capture_workflows_engagement_events = true`,
                [team.id],
                'test-capture-engagement-events'
            )
        }
        beforeEach(async () => {
            const actualFetch = jest.requireActual('~/common/utils/request').fetch as jest.Mock
            mockFetch.mockImplementation((...args: any[]): Promise<any> => {
                return actualFetch(...args) as any
            })
            await insertIntegration(hub.postgres, team.id, {
                id: getIntegrationId(1),
                kind: 'email',
                config: {
                    email: 'test@posthog-test.com',
                    name: 'Test User',
                    domain: 'posthog-test.com',
                    verified: true,
                    provider: 'ses',
                },
            })
            invocation = createExampleInvocation({ team_id: team.id, id: 'function-1' })
            invocation.id = 'invocation-1'
            invocation.state.vmState = {
                stack: [],
            } as any
            invocation.queueParameters = createEmailParams({
                from: { integrationId: 1 },
            })
        })

        it.each([
            [
                'the sender',
                {},
                'Email address is not verified. The following identities failed the check in region EU-CENTRAL-1: Test@Posthog-Test.com',
                'email_sender_unverified',
            ],
            [
                'the sender in the older format',
                {},
                'Email address not verified "Test User" <test@posthog-test.com>',
                'email_sender_unverified',
            ],
            [
                'only the recipient',
                {},
                'Email address is not verified. The following identities failed the check in region EU-CENTRAL-1: test@example.com',
                'email_failed',
            ],
            [
                'only recipients whose addresses contain the sender',
                { to: { email: 'test@posthog-test.com.au', name: 'Test User' }, cc: 'xtest@posthog-test.com' },
                'Email address is not verified. The following identities failed the check in region EU-CENTRAL-1: test@posthog-test.com.au, xtest@posthog-test.com',
                'email_failed',
            ],
            ['no identity', {}, 'Illegal address', 'email_failed'],
        ])(
            'fails a send SES rejects for %s and counts it as an unverified sender only when the sender is unverified',
            async (_name, recipients, sesMessage, countedSeries) => {
                invocation.queueParameters = createEmailParams({ from: { integrationId: 1 }, ...recipients })
                ses.failWith({ status: 400, type: 'MessageRejected', message: sesMessage })

                const result = await service.executeSendEmail(invocation)

                expect(result.error).toEqual(`Failed to send email via SES: ${sesMessage}`)
                expect(result.metrics.map(({ metric_name }) => metric_name)).toEqual(['email_failed'])
                expect(await emailSeriesCountedFor(result)).toEqual({ [countedSeries]: 1 })
            }
        )

        it.each([
            [
                'an ordinary template',
                {},
                '$pageview',
                { ph_id: expect.stringMatching(/^[A-Za-z0-9_-]+$/), ph_msg: 'invocation-1' },
            ],
            [
                'a sensitive template',
                { sensitive: true },
                '$pageview',
                { ph_id: expect.stringMatching(/^[A-Za-z0-9_-]+$/), ph_msg: 'invocation-1', ph_sensitive: 'true' },
            ],
            [
                'a transactional email run',
                {},
                TRANSACTIONAL_EMAIL_EVENT,
                { ph_id: expect.stringMatching(/^[A-Za-z0-9_-]+$/), ph_msg: 'invocation-1', ph_email_status: 'true' },
            ],
            [
                'a transactional email from a template',
                { template_uuid: '0190e3a1-aaaa-7000-8000-00000000abcd' },
                TRANSACTIONAL_EMAIL_EVENT,
                {
                    ph_id: expect.stringMatching(/^[A-Za-z0-9_-]+$/),
                    ph_msg: 'invocation-1',
                    ph_email_status: 'true',
                    ph_template_id: '0190e3a1-aaaa-7000-8000-00000000abcd',
                },
            ],
            [
                'a code send by key',
                { template_key: 'welcome_v2' },
                TRANSACTIONAL_EMAIL_EVENT,
                {
                    ph_id: expect.stringMatching(/^[A-Za-z0-9_-]+$/),
                    ph_msg: 'invocation-1',
                    ph_email_status: 'true',
                    ph_template_key: 'welcome_v2',
                },
            ],
            [
                'a code send by a key longer than an SES tag allows',
                { template_key: 'k'.repeat(257) },
                TRANSACTIONAL_EMAIL_EVENT,
                { ph_id: expect.stringMatching(/^[A-Za-z0-9_-]+$/), ph_msg: 'invocation-1', ph_email_status: 'true' },
            ],
            [
                'a transactional email whose template id SES would reject',
                { template_uuid: 'not a tag value' },
                TRANSACTIONAL_EMAIL_EVENT,
                { ph_id: expect.stringMatching(/^[A-Za-z0-9_-]+$/), ph_msg: 'invocation-1', ph_email_status: 'true' },
            ],
            [
                'a transactional email whose template id has a dot',
                { template_uuid: 'template.v2' },
                TRANSACTIONAL_EMAIL_EVENT,
                { ph_id: expect.stringMatching(/^[A-Za-z0-9_-]+$/), ph_msg: 'invocation-1', ph_email_status: 'true' },
            ],
            [
                'a workflow email made from a template',
                { template_uuid: '0190e3a1-aaaa-7000-8000-00000000abcd' },
                '$pageview',
                { ph_id: expect.stringMatching(/^[A-Za-z0-9_-]+$/), ph_msg: 'invocation-1' },
            ],
        ])('should send an email if verified, for %s', async (_name, extraMetadata, triggerEvent, expectedTags) => {
            invocation.hogFunction.metadata = { message_category_type: 'transactional', ...extraMetadata }
            invocation.state.globals.event.event = triggerEvent
            const result = await createService({ templateTagsTeams: String(team.id) }).executeSendEmail(invocation)
            expect(result.error).toBeUndefined()
            expect(result.emailSendResult).toEqual({ status: 'accepted' })
            // The SES tag carries the short unsigned code (no dot); the signed code (with distinct_id)
            // rides in the header.
            expect(ses.sent).toEqual([
                expect.objectContaining({
                    configurationSet: 'posthog-messaging',
                    html: 'Test HTML',
                    text: 'Test Text',
                    subject: 'Test Subject',
                    charsets: { subject: 'UTF-8', text: 'UTF-8', html: 'UTF-8' },
                    to: ['"Test User" <test@example.com>'],
                    tags: expectedTags,
                    feedbackForwardingAddress: 'test@posthog-test.com',
                    from: '"Test User" <test@posthog-test.com>',
                }),
            ])
        })

        it('tags a workflow email step with one message id across a retry and a rerun, and a new one on a loop', async () => {
            const sendStep = async (step: { actionStepCount: number; attempts: number; rerunAttempts: number }) => {
                invocation.state.actionId = 'email-step'
                invocation.state.actionStepCount = step.actionStepCount
                invocation.state.attempts = step.attempts
                invocation.state.rerunAttempts = step.rerunAttempts
                expect((await service.executeSendEmail(invocation)).emailSendResult).toEqual({ status: 'accepted' })
            }

            await sendStep({ actionStepCount: 2, attempts: 0, rerunAttempts: 0 })
            await sendStep({ actionStepCount: 2, attempts: 1, rerunAttempts: 0 })
            await sendStep({ actionStepCount: 2, attempts: 0, rerunAttempts: 1 })
            await sendStep({ actionStepCount: 5, attempts: 0, rerunAttempts: 0 })

            const tags = ses.sent.map((sent) => sent.tags.ph_msg)
            const uuidV5 = expect.stringMatching(/^[0-9a-f]{8}-[0-9a-f]{4}-5[0-9a-f]{3}-[0-9a-f]{4}-[0-9a-f]{12}$/)
            expect(tags).toEqual([uuidV5, uuidV5, uuidV5, uuidV5])
            const [first, retry, rerun, loop] = tags
            expect([retry, rerun]).toEqual([first, first])
            expect(loop).not.toEqual(first)
        })

        it('names the template the email was rendered with, after its step moves to another template', async () => {
            await captureEngagementEvents()
            invocation.hogFunction.metadata = { message_category_type: 'transactional', template_uuid: 'template-2' }
            invocation.state.globals.event.event = TRANSACTIONAL_EMAIL_EVENT
            invocation.queueParameters = createEmailParams({
                from: { integrationId: 1 },
                template: { template_uuid: 'template-1' },
            })

            const result = await createService({ templateTagsTeams: String(team.id) }).executeSendEmail(invocation)

            expect(result.error).toBeUndefined()
            expect(ses.sent[0].tags).toMatchObject({ ph_template_id: 'template-1' })
            expect(result.capturedPostHogEvents[0].properties.$email_template_id).toEqual('template-1')
        })

        it('tags a code send with the tags its caller set, on SES and on its sent event', async () => {
            await captureEngagementEvents()
            invocation.hogFunction.metadata = { message_category_type: 'transactional' }
            invocation.state.globals.event.event = TRANSACTIONAL_EMAIL_EVENT
            invocation.queueParameters = createEmailParams({
                from: { integrationId: 1 },
                tags: { plan: 'pro', flow: 'order-shipped' },
            })

            const result = await service.executeSendEmail(invocation)

            expect(result.error).toBeUndefined()
            expect(ses.sent[0].tags).toMatchObject({ ph_tag_plan: 'pro', ph_tag_flow: 'order-shipped' })
            expect(result.capturedPostHogEvents[0].properties.$email_tags).toEqual({
                plan: 'pro',
                flow: 'order-shipped',
            })
        })

        it('sends a transactional email without template tags for a team outside the template tags allowlist', async () => {
            await captureEngagementEvents()
            invocation.hogFunction.metadata = {
                message_category_type: 'transactional',
                template_uuid: '0190e3a1-aaaa-7000-8000-00000000abcd',
                template_key: 'welcome_v2',
            }
            invocation.state.globals.event.event = TRANSACTIONAL_EMAIL_EVENT

            const result = await createService({ templateTagsTeams: String(team.id + 1) }).executeSendEmail(invocation)

            expect(result.error).toBeUndefined()
            expect(ses.sent[0].tags).toEqual({
                ph_id: expect.stringMatching(/^[A-Za-z0-9_-]+$/),
                ph_msg: 'invocation-1',
                ph_email_status: 'true',
            })
            expect(result.capturedPostHogEvents[0].properties).toMatchObject({
                $email_template_id: '0190e3a1-aaaa-7000-8000-00000000abcd',
                $email_template_key: 'welcome_v2',
            })
        })

        const sesAccepts = (): void => {}
        const sesRejects = (): void => {
            ses.failWith({ status: 400, type: 'MessageRejected', message: 'SES error' })
        }
        const teamSuspended = (): void => {
            sesAccepts()
            jest.spyOn(service['teamWorkflowsConfigService'], 'getEmailSendingSuspension').mockResolvedValue('staff')
        }
        const workflowPaused = (): void => {
            sesAccepts()
            invocation.hogFunction.metadata = { email_sending_paused_at: '2026-01-01T00:00:00Z' }
        }
        const recipientMissing = (): void => {
            sesAccepts()
            invocation.queueParameters = createEmailParams({
                from: { integrationId: 1 },
                to: { email: '', name: 'Test User' },
            })
        }
        const recipientSuppressed = (): void => {
            sesAccepts()
            jest.spyOn(service['emailSuppressionService'], 'isSuppressed').mockResolvedValue(true)
        }
        const sesAcceptsTracked = (): void => {
            sesAccepts()
            invocation.hogFunction.metadata = { message_category_type: 'transactional' }
        }
        const trackingOff = (): void => {
            sesAccepts()
            invocation.hogFunction.metadata = { message_category_type: 'transactional', tracking_enabled: false }
        }
        const sesRejectsTrackingOff = (): void => {
            sesRejects()
            invocation.hogFunction.metadata = { message_category_type: 'transactional', tracking_enabled: false }
        }
        const codeSendClicksOff = (): void => {
            sesAcceptsTracked()
            invocation.state.send = { tracking: { captureEngagement: true, clicks: false } }
        }
        const codeSendOpensOff = (): void => {
            sesAcceptsTracked()
            invocation.state.send = { tracking: { captureEngagement: true, opens: false } }
        }
        describe('attachments', () => {
            let bucket: BucketProxy
            let pdf: StoredFile
            let logo: StoredFile
            let recipient: string
            let emailStatus: EmailStatusService
            let statusProducer: KafkaProducerWrapper
            let statusReader: KafkaConsumer
            let statusOffsetsBeforeSend: TopicPartitionOffset[]

            const send = (files: StoredFile[], integrationId = 1): void => {
                invocation.queueParameters = createEmailParams({
                    from: { integrationId },
                    to: { email: recipient, name: 'Test User' },
                    attachments: files.map((file) => file.metadata),
                })
            }
            const inOneAdmission = async <T>(files: StoredFile['metadata'][], sends: () => Promise<T>): Promise<T> => {
                const registry = new InFlightRegistry({
                    budgetBytes: Number.MAX_SAFE_INTEGER,
                    heapLimitBytes: Number.MAX_SAFE_INTEGER,
                    maxInFlight: 1,
                })
                const admission = registry.tryStart(files, sends)
                return await (admission as Extract<typeof admission, { started: unknown }>).started
            }
            const admittingEachSendWithFiles = (emailService: EmailService): EmailService => {
                const executeSendEmail = emailService.executeSendEmail.bind(emailService)
                emailService.executeSendEmail = (sent, isTest = false) => {
                    const files = sent.queueParameters?.type === 'email' ? (sent.queueParameters.attachments ?? []) : []
                    return files.length && !isTest
                        ? inOneAdmission(files, () => executeSendEmail(sent, isTest))
                        : executeSendEmail(sent, isTest)
                }
                return emailService
            }
            const sender = ({
                teamDailyCap,
                teamConfigDb,
                attachmentSendDeadlineMs,
                textPartTeams,
                admits = 'each send with files',
            }: {
                teamDailyCap?: number
                teamConfigDb?: PostgresRouter
                attachmentSendDeadlineMs?: number
                textPartTeams?: string
                admits?: 'each send with files' | 'nothing'
            } = {}): EmailService => {
                const emailService = createService(
                    {
                        ...(teamDailyCap
                            ? { teamEmailCapMode: 'enforce', teamEmailTierDailyCaps: [teamDailyCap] }
                            : {}),
                        attachmentSendDeadlineMs,
                        textPartTeams,
                    },
                    {
                        workflowEmailRateLimiter: createRateLimiter('workflow-email-test'),
                        teamEmailRateLimiter: createRateLimiter('team-email-test'),
                    },
                    { attachmentStore: bucket.store(), teamConfigDb, emailStatusService: emailStatus }
                )
                return admits === 'nothing' ? emailService : admittingEachSendWithFiles(emailService)
            }
            const sesThrottles: FakeSesFault = {
                status: 429,
                type: 'TooManyRequestsException',
                message: 'Maximum sending rate exceeded.',
            }
            const sendAsTransactionalEmail = (): void => {
                invocation.id = new UUIDT().toString()
                invocation.state.globals.event.event = TRANSACTIONAL_EMAIL_EVENT
            }
            const statusTopicEndOffsets = async (): Promise<TopicPartitionOffset[]> => {
                const metadata = await new Promise<Metadata>((resolve, reject) =>
                    statusReader.getMetadata({ topic: KAFKA_EMAIL_STATUS, timeout: 10_000 }, (error, data) =>
                        error ? reject(error) : resolve(data)
                    )
                )
                const partitions = metadata.topics.find((topic) => topic.name === KAFKA_EMAIL_STATUS)!.partitions
                return await Promise.all(
                    partitions.map(
                        ({ id: partition }) =>
                            new Promise<TopicPartitionOffset>((resolve, reject) =>
                                statusReader.queryWatermarkOffsets(
                                    KAFKA_EMAIL_STATUS,
                                    partition,
                                    10_000,
                                    (error, offsets) =>
                                        error
                                            ? reject(error)
                                            : resolve({
                                                  topic: KAFKA_EMAIL_STATUS,
                                                  partition,
                                                  offset: offsets.highOffset,
                                              })
                                )
                            )
                    )
                )
            }
            const recordedEmailStatuses = async (): Promise<Record<string, any>[]> => {
                await emailStatus.flush()
                await statusProducer.flush()
                const endOffsets = await statusTopicEndOffsets()
                const nextOffsets = new Map(statusOffsetsBeforeSend.map(({ partition, offset }) => [partition, offset]))
                const consumed: Message[] = []
                const deadline = Date.now() + 10_000
                statusReader.assign(statusOffsetsBeforeSend)
                try {
                    while (endOffsets.some(({ partition, offset }) => (nextOffsets.get(partition) ?? 0) < offset)) {
                        if (Date.now() > deadline) {
                            throw new Error(`email status rows up to ${JSON.stringify(endOffsets)} never arrived`)
                        }
                        const batch = await new Promise<Message[]>((resolve, reject) =>
                            statusReader.consume(100, (error, messages) => (error ? reject(error) : resolve(messages)))
                        )
                        for (const message of batch) {
                            nextOffsets.set(message.partition, message.offset + 1)
                            consumed.push(message)
                        }
                    }
                } finally {
                    statusReader.unassign()
                }
                return consumed
                    .map((message) => parseJSON(message.value!.toString()) as Record<string, any>)
                    .filter((row) => row.message_id === invocation.id)
            }
            const failedEmailStatus = (reason: string): Record<string, any> =>
                expect.objectContaining({
                    team_id: team.id,
                    message_id: invocation.id,
                    status: 'failed',
                    reason,
                    sending_domain: 'posthog-test.com',
                })
            const deliveredFiles = [
                () => ({
                    filename: 'report.pdf',
                    contentType: 'application/pdf',
                    contentId: undefined,
                    inline: false,
                    bytes: pdf.bytes,
                }),
                () => ({
                    filename: 'logo.png',
                    contentType: 'image/png',
                    contentId: 'logo',
                    inline: true,
                    bytes: logo.bytes,
                }),
            ]
            const maildevDelivered = async (): Promise<DeliveredEmail[]> => {
                const { fetch: get } = jest.requireActual('~/common/utils/request')
                const emails: any[] = await (await get(`${mailDevWebUrl}/email`)).json()
                const bytesOf = async (emailId: string, attachment: any): Promise<Buffer> =>
                    Buffer.from(
                        await (
                            await get(`${mailDevWebUrl}/email/${emailId}/attachment/${attachment.generatedFileName}`)
                        ).text()
                    )
                return await Promise.all(
                    emails
                        .filter((email) => email.to.some((to: { address: string }) => to.address === recipient))
                        .map(async (email) => ({
                            to: email.to.map((to: { address: string }) => to.address),
                            attachments: await Promise.all(
                                (email.attachments ?? []).map(async (attachment: any) => ({
                                    filename: attachment.fileName,
                                    contentType: attachment.contentType,
                                    contentId:
                                        attachment.contentDisposition === 'inline' ? attachment.contentId : undefined,
                                    inline: attachment.contentDisposition === 'inline',
                                    bytes: await bytesOf(email.id, attachment),
                                }))
                            ),
                        }))
                )
            }

            beforeAll(async () => {
                await ensureKafkaTopics([KAFKA_EMAIL_STATUS])
            })
            beforeEach(async () => {
                bucket = await BucketProxy.start()
                statusProducer = await KafkaProducerWrapper.create(hub.KAFKA_CLIENT_RACK)
                statusReader = new KafkaConsumer(
                    {
                        'group.id': `email-status-reader-${randomUUID()}`,
                        'metadata.broker.list': hub.KAFKA_HOSTS,
                        'enable.auto.commit': false,
                    },
                    {}
                )
                await new Promise((resolve, reject) =>
                    statusReader.connect({}, (error, data) => (error ? reject(error) : resolve(data)))
                )
                statusReader.setDefaultConsumeTimeout(100)
                statusOffsetsBeforeSend = await statusTopicEndOffsets()
                const cdpConfig = getDefaultCdpConfig()
                emailStatus = new EmailStatusService(
                    createCdpOutputsRegistry().build(
                        new KafkaProducerRegistry<CdpProducerName>({
                            [WARPSTREAM_INGESTION_PRODUCER]: statusProducer,
                            [WARPSTREAM_CYCLOTRON_PRODUCER]: statusProducer,
                            [WAREHOUSE_PRODUCER]: statusProducer,
                            [MSK_CDP_INTAKE_PRODUCER]: statusProducer,
                        }),
                        cdpConfig
                    ),
                    cdpConfig,
                    10_000
                )
                recipient = `${randomUUID()}@example.com`
                pdf = await uploadAttachment(team.id, { filename: 'report.pdf', contentType: 'application/pdf' })
                logo = await uploadAttachment(team.id, {
                    filename: 'logo.png',
                    contentType: 'image/png',
                    contentId: 'logo',
                })
                send([pdf, logo])
            })
            afterEach(async () => {
                stopAnsweringLookups()
                await bucket.close()
                await statusProducer.disconnect()
                await new Promise((resolve, reject) =>
                    statusReader.disconnect((error, data) => (error ? reject(error) : resolve(data)))
                )
            })

            it.each([
                ['through SES', 'ses', null],
                ['through SES on the retry after SES throttled the first try', 'ses', 'sesThrottles'],
                ['through SES on the retry after the bucket failed the first try', 'ses', 'bucketRefuses'],
                ['through maildev', 'maildev', null],
            ])('delivers the stored files as attachments %s', async (_name, provider, firstTryFault) => {
                if (provider === 'maildev') {
                    await insertIntegration(hub.postgres, team.id, {
                        id: getIntegrationId(2),
                        kind: 'email',
                        config: {
                            email: 'test@posthog-test.com',
                            name: 'Test User',
                            domain: 'posthog-test.com',
                            verified: true,
                            provider: 'maildev',
                        },
                    })
                    send([pdf, logo], 2)
                }
                const emailService = sender()
                if (firstTryFault === 'sesThrottles') {
                    ses.failOnce(sesThrottles)
                }
                bucket.answer = firstTryFault === 'bucketRefuses' ? 'refuse' : 'pass'

                let result = await emailService.executeSendEmail(invocation)
                if (firstTryFault) {
                    expect(ses.sent).toEqual([])
                    expect(result.finished).toBe(false)
                    expect(result.error).toBeUndefined()
                    expect(result.invocation.queueScheduledAt!.toMillis()).toBeGreaterThan(Date.now())
                    ses.failWith(null)
                    bucket.answer = 'pass'
                    result = await emailService.executeSendEmail(result.invocation)
                }

                expect(result.error).toBeUndefined()
                expect(result.finished).toBe(true)
                const delivered =
                    provider === 'ses'
                        ? deliveredTo(ses, recipient)
                        : await waitForExpect(async () => {
                              const emails = await maildevDelivered()
                              expect(emails).toHaveLength(1)
                              return emails
                          })
                const inFilenameOrder = (files: FakeSesAttachment[]): FakeSesAttachment[] =>
                    [...files].sort((a, b) => a.filename.localeCompare(b.filename))
                expect(
                    delivered.map((email) => ({ ...email, attachments: inFilenameOrder(email.attachments) }))
                ).toEqual([
                    {
                        to: [expect.stringContaining(recipient)],
                        attachments: inFilenameOrder(deliveredFiles.map((file) => file())),
                    },
                ])
            })

            it.each([
                [
                    'a transactional email with click tracking off',
                    { click_tracking_enabled: false },
                    undefined,
                    'clicks_untracked',
                ],
                ['a sensitive transactional email', { sensitive: true }, undefined, 'clicks_untracked'],
                [
                    'a sensitive transactional email that turns click tracking back on',
                    { sensitive: true, click_tracking_enabled: true },
                    undefined,
                    '',
                ],
                [
                    'a code send with opens on and clicks off',
                    {},
                    { tracking: { captureEngagement: true, clicks: false } },
                    'clicks_untracked',
                ],
            ])(
                'publishes the click tracking reason on the sent row of %s',
                async (_case, metadata, sendState, reason) => {
                    send([])
                    sendAsTransactionalEmail()
                    invocation.hogFunction.metadata = { message_category_type: 'transactional', ...metadata }
                    if (sendState) {
                        invocation.state.send = sendState
                    }

                    const result = await sender().executeSendEmail(invocation)

                    expect(result.error).toBeUndefined()
                    expect(await recordedEmailStatuses()).toEqual([
                        expect.objectContaining({
                            team_id: team.id,
                            message_id: invocation.id,
                            status: 'sent',
                            reason,
                            provider_message_id: ses.sent.at(-1)?.messageId,
                        }),
                    ])
                }
            )

            it('publishes the SES message id on the sent row of a send with files', async () => {
                sendAsTransactionalEmail()
                invocation.hogFunction.metadata = { message_category_type: 'transactional' }

                const result = await sender().executeSendEmail(invocation)

                expect(result.error).toBeUndefined()
                expect(ses.sent.at(-1)?.attachments).toHaveLength(2)
                expect(await recordedEmailStatuses()).toEqual([
                    expect.objectContaining({ status: 'sent', provider_message_id: ses.sent.at(-1)?.messageId }),
                ])
            })

            it.each([
                ['with files that SES accepts', (): StoredFile[] => [pdf], sesAccepts, 'success', 'true', 'false'],
                ['without files that SES accepts', (): StoredFile[] => [], sesAccepts, 'success', 'false', 'true'],
                ['with files that SES rejects', (): StoredFile[] => [pdf], sesRejects, 'error', 'true', 'false'],
                ['without files that SES rejects', (): StoredFile[] => [], sesRejects, 'error', 'false', 'true'],
            ])(
                'times a send %s apart from the other kind',
                async (_case, files, sesAnswer, sesResult, counted, untouched) => {
                    invocation.queue = 'email'
                    invocation.queueDueAt = DateTime.utc().minus({ seconds: 5 })
                    send(files())
                    sesAnswer()
                    const latencyCounts = async (withFiles: string): Promise<number[]> => [
                        await metricTotal(
                            'cdp_ses_send_duration_ms',
                            { result: sesResult, with_files: withFiles },
                            'cdp_ses_send_duration_ms_count'
                        ),
                        await metricTotal(
                            'cdp_ses_send_duration_ms',
                            { with_files: withFiles },
                            'cdp_ses_send_duration_ms_count'
                        ),
                        await metricTotal(
                            'cdp_email_queue_to_send_ms',
                            { with_files: withFiles },
                            'cdp_email_queue_to_send_ms_count'
                        ),
                    ]
                    const allSeries = async (): Promise<number[]> => [
                        await metricTotal('cdp_ses_send_duration_ms', {}, 'cdp_ses_send_duration_ms_count'),
                        await metricTotal('cdp_email_queue_to_send_ms', {}, 'cdp_email_queue_to_send_ms_count'),
                    ]
                    const acceptCount = (withFiles: string): Promise<number> =>
                        metricTotal(
                            'cdp_email_accept_to_ses_ms',
                            withFiles === 'true'
                                ? { with_files: withFiles, mode: 'one_attempt' }
                                : { with_files: withFiles },
                            'cdp_email_accept_to_ses_ms_count'
                        )
                    const countedBefore = await latencyCounts(counted)
                    const untouchedBefore = await latencyCounts(untouched)
                    const allSeriesBefore = await allSeries()
                    const acceptCountedBefore = await acceptCount(counted)
                    const acceptUntouchedBefore = await acceptCount(untouched)

                    const result = await sender().executeSendEmail(invocation)

                    expect(result.error).toEqual(
                        sesResult === 'error' ? expect.stringContaining('SES error') : undefined
                    )
                    expect(await latencyCounts(counted)).toEqual(countedBefore.map((count) => count + 1))
                    expect(await latencyCounts(untouched)).toEqual(untouchedBefore)
                    expect(await allSeries()).toEqual(allSeriesBefore.map((count) => count + 1))
                    expect(await acceptCount(counted)).toBe(acceptCountedBefore + (sesResult === 'success' ? 1 : 0))
                    expect(await acceptCount(untouched)).toBe(acceptUntouchedBefore)
                }
            )

            describe('team budget across load retries', () => {
                it.each([
                    ['charged it', false],
                    ['could not look up the tier', true],
                ])('charges it once when the first try %s', async (_name, tierLookupFails) => {
                    let firstTry = true
                    const teamConfigDb = await postgresThatDropsConnections(
                        hub.DATABASE_URL,
                        () => firstTry && tierLookupFails
                    )
                    const emailService = sender({ teamDailyCap: 2, teamConfigDb: teamConfigDb.postgres })
                    bucket.answer = 'refuse'

                    const retried = await emailService.executeSendEmail(invocation)
                    firstTry = false
                    bucket.answer = 'pass'
                    const result = await emailService.executeSendEmail(retried.invocation)
                    await teamConfigDb.close()

                    expect(retried.finished).toBe(false)
                    expect(result.error).toBeUndefined()
                    expect(result.finished).toBe(true)
                    expect(deliveredTo(ses, recipient)).toHaveLength(1)
                    expect(await sendsLeftInTheTeamBudget(emailService)).toBe(1)
                })

                it('claims the workflow limit for an email that carries the pacing marker of another email step', async () => {
                    const emailService = sender()
                    invocation.hogFunction.metadata = { email_sending_rate_limit: { count: 1, period: 'hour' } }
                    const paid = await emailService.executeSendEmail(invocation)
                    invocation.id = new UUIDT().toString()
                    invocation.queueMetadata = { workflowRateClaimed: 'another-email-step:3' }

                    const result = await emailService.executeSendEmail(invocation)

                    expect(paid.finished).toBe(true)
                    expect(result.finished).toBe(false)
                    expect(deliveredTo(ses, recipient)).toHaveLength(1)
                })

                type FailTheTry = (emailService: EmailService) => void
                const aDequeueAfterTheDueTimeMs = 250
                const untilDue = (retry: CyclotronJobInvocationHogFunction): number => {
                    const msToDue = Math.max(0, (retry.queueScheduledAt?.toMillis() ?? 0) - Date.now())
                    jest.setSystemTime(Date.now() + msToDue + aDequeueAfterTheDueTimeMs)
                    return msToDue
                }
                const onTheTestClock = async (run: () => Promise<void>): Promise<void> => {
                    jest.useFakeTimers({
                        now: Date.now(),
                        doNotFake: [
                            'nextTick',
                            'queueMicrotask',
                            'setImmediate',
                            'clearImmediate',
                            'setTimeout',
                            'clearTimeout',
                            'setInterval',
                            'clearInterval',
                            'hrtime',
                            'performance',
                        ],
                    })
                    try {
                        await run()
                    } finally {
                        jest.useRealTimers()
                    }
                }
                const downloadFails: FailTheTry = () => {
                    bucket.answer = 'refuse'
                }
                const sesRefusesItsFirstConnection: FailTheTry = (emailService) =>
                    sesRefusesTheFirstConnection(emailService)
                const sesThrottlesOnce: FailTheTry = () => ses.failOnce(sesThrottles)

                const sendAfterFailedTries = async (
                    emailService: EmailService,
                    failedTries: FailTheTry[]
                ): Promise<Awaited<ReturnType<EmailService['executeSendEmail']>>> => {
                    let next = invocation
                    for (const failTheTry of failedTries) {
                        failTheTry(emailService)
                        const tried = await emailService.executeSendEmail(next)
                        expect(tried.finished).toBe(false)
                        bucket.answer = 'pass'
                        next = tried.invocation
                        untilDue(next)
                    }
                    return emailService.executeSendEmail(next)
                }

                it.each<[string, number, FailTheTry[]]>([
                    ['a download that fails', 1, [downloadFails]],
                    ['SES refusing the first connection', 0, [sesRefusesItsFirstConnection]],
                    ['SES throttling the first request', 0, [sesThrottlesOnce]],
                ])(
                    'claims the workflow limit again for the retry after %s, so the retry parks for the next slot and sends once in it, with %s sends left in a team budget of two',
                    async (_cause, sendsLeftInTheBudget, failedTries) => {
                        const emailService = sender({ teamDailyCap: 2 })
                        invocation.hogFunction.metadata = { email_sending_rate_limit: { count: 10, period: 'minute' } }
                        let parked!: Awaited<ReturnType<EmailService['executeSendEmail']>>
                        let sentBeforeTheNextSlot = 0
                        let msToTheNextSlot = 0
                        let retried!: Awaited<ReturnType<EmailService['executeSendEmail']>>
                        let sendsLeft = 0

                        await onTheTestClock(async () => {
                            parked = await sendAfterFailedTries(emailService, failedTries)
                            sentBeforeTheNextSlot = deliveredTo(ses, recipient).length
                            msToTheNextSlot = untilDue(parked.invocation)
                            retried = await emailService.executeSendEmail(parked.invocation)
                            sendsLeft = await sendsLeftInTheTeamBudget(emailService)
                        })

                        expect({
                            parked: parked.finished,
                            sentBeforeTheNextSlot,
                            nextSlotWithinSeconds: msToTheNextSlot < 10_000,
                            retried: retried.finished,
                            delivered: deliveredTo(ses, recipient),
                            sendsLeftInTheBudget: sendsLeft,
                        }).toEqual({
                            parked: false,
                            sentBeforeTheNextSlot: 0,
                            nextSlotWithinSeconds: true,
                            retried: true,
                            delivered: [
                                {
                                    to: [expect.stringContaining(recipient)],
                                    attachments: deliveredFiles.map((file) => file()),
                                },
                            ],
                            sendsLeftInTheBudget,
                        })
                    }
                )

                it.each<[string, number, FailTheTry[]]>([
                    ['a download that fails', 1, [downloadFails]],
                    ['SES refusing the first connection', 0, [sesRefusesItsFirstConnection]],
                    ['SES throttling the first request', 0, [sesThrottlesOnce]],
                    [
                        'a failed download and then a refused connection',
                        0,
                        [downloadFails, sesRefusesItsFirstConnection],
                    ],
                ])(
                    'sends the retry after %s once, with %s sends left in a team budget of two',
                    async (_cause, sendsLeftInTheBudget, failedTries) => {
                        const emailService = sender({ teamDailyCap: 2 })
                        let result!: Awaited<ReturnType<EmailService['executeSendEmail']>>
                        let sendsLeft = 0

                        await onTheTestClock(async () => {
                            result = await sendAfterFailedTries(emailService, failedTries)
                            sendsLeft = await sendsLeftInTheTeamBudget(emailService)
                        })

                        expect(deliveredTo(ses, recipient)).toEqual([
                            {
                                to: [expect.stringContaining(recipient)],
                                attachments: deliveredFiles.map((file) => file()),
                            },
                        ])
                        expect(result.error).toBeUndefined()
                        expect(result.finished).toBe(true)
                        expect(sendsLeft).toBe(sendsLeftInTheBudget)
                    }
                )
            })

            it.each(['preheader', 'subject'])(
                'sends nothing and fails as message_too_large when the %s carries the final message past the size limit',
                async (field) => {
                    invocation.queueParameters = createEmailParams({
                        from: { integrationId: 1 },
                        to: { email: recipient, name: 'Test User' },
                        attachments: [pdf.metadata],
                        [field]: 'x'.repeat((MESSAGE_MAX_BYTES * 3) / 4),
                    })

                    const result = await sender().executeSendEmail(invocation)

                    expect(result.finished).toBe(true)
                    expect(result.error).toMatch(/^message_too_large: /)
                    expect(ses.sent).toEqual([])
                }
            )

            const longHtml = `<p>${'x'.repeat(200_000)}</p>`
            // Leaves room for the html and half of its text part, so the message fits only without the text part.
            const fileBytesThatLeaveNoRoomForText = Math.floor(
                (((MESSAGE_MAX_BYTES - estimateMessageBytes([], [longHtml, 'x'.repeat(100_000)])) * 76) / 78) * 0.75
            )

            it.each([
                ['with a text part when it fits beside them', 0, '<p>Hello</p>', 'Hello'],
                [
                    'without a text part when one would carry it past the size limit',
                    fileBytesThatLeaveNoRoomForText,
                    longHtml,
                    undefined,
                ],
            ])('sends html-only content with files %s', async (_name, fileBytes, html, expectedText) => {
                const file = fileBytes
                    ? await uploadAttachment(team.id, { filename: 'large.pdf' }, Buffer.alloc(fileBytes, 1))
                    : pdf
                invocation.queueParameters = createEmailParams({
                    from: { integrationId: 1 },
                    to: { email: recipient, name: 'Test User' },
                    attachments: [file.metadata],
                    html,
                    text: '',
                })

                const result = await sender({ textPartTeams: String(team.id) }).executeSendEmail(invocation)

                expect(result.error).toBeUndefined()
                // A projection, so a failure does not print the file bytes.
                expect(
                    ses.sent.map(({ text, attachments }) => ({ text, files: attachments.map((a) => a.filename) }))
                ).toEqual([{ text: expectedText, files: [file.metadata.filename] }])
            })

            it.each([
                ['was never uploaded', () => Promise.resolve(attachmentFile())],
                ['belongs to another team', async () => await uploadAttachment(team.id + 1, { filename: 'a.pdf' })],
            ])(
                'fails as attachments_missing, sends nothing and stops the other downloads when a file %s',
                async (_name, otherFile) => {
                    sendAsTransactionalEmail()
                    send([pdf, await otherFile()])
                    bucket.answer = 'holdFilesItHas'

                    const result = await sender().executeSendEmail(invocation)

                    expect(result).toMatchObject({
                        finished: true,
                        error: expect.stringMatching(/^attachments_missing: /),
                    })
                    expect(ses.sent).toEqual([])
                    expect(await recordedEmailStatuses()).toEqual([failedEmailStatus('attachments_missing')])
                    await waitForExpect(() => expect(bucket.abandonedRequests).toBe(1), 3000)
                }
            )

            const outcomeOf = (result: Awaited<ReturnType<EmailService['executeSendEmail']>>) => ({
                finished: result.finished,
                error: result.error,
                retryLater: (result.invocation.queueScheduledAt?.toMillis() ?? 0) > Date.now(),
            })
            const sent = { finished: true, error: undefined, retryLater: false }
            const retriedLoad = { finished: false, error: undefined, retryLater: true }

            it('after an email abandoned a download mid-body, the next email in the same admission loads its files and sends', async () => {
                const emailService = sender({ attachmentSendDeadlineMs: 2_000, admits: 'nothing' })
                const logoRef = { filename: 'logo.png', contentType: 'image/png', contentId: 'logo' }
                logo = attachmentFile(logoRef)
                send([pdf, logo])
                bucket.answer = 'stallFileBodies'

                const { first, second } = await inOneAdmission([pdf.metadata, logo.metadata], async () => {
                    const first = await emailService.executeSendEmail(invocation)
                    await uploadAttachment(team.id, logoRef, logo.bytes)
                    bucket.answer = 'pass'
                    return { first, second: await emailService.executeSendEmail(invocation) }
                })

                expect(first.error).toMatch(/^attachments_missing: /)
                await waitForExpect(() => expect(bucket.abandonedRequests).toBe(1), 3000)
                expect(outcomeOf(second)).toEqual(sent)
                expect(deliveredTo(ses, recipient)).toEqual([
                    { to: [expect.stringContaining(recipient)], attachments: deliveredFiles.map((file) => file()) },
                ])
            })

            it.each([
                [
                    'loads its files and sends only once that call settles',
                    true,
                    3_000,
                    sent,
                    () => [
                        { to: [expect.stringContaining(recipient)], attachments: deliveredFiles.map((file) => file()) },
                    ],
                ],
                ['reschedules as a load retry once its deadline passes', false, 1_000, retriedLoad, () => []],
            ])(
                'when a flow sends its next email inline while the SES call of the email before still waits for its credentials, it %s',
                async (_name, credentialsArrive, attachmentSendDeadlineMs, expected, inbox) => {
                    const emailService = sender({ attachmentSendDeadlineMs, admits: 'nothing' })
                    let giveCredentials!: () => void
                    const credentials = new Promise<{ accessKeyId: string; secretAccessKey: string }>((resolve) => {
                        giveCredentials = () =>
                            resolve({ accessKeyId: 'AKIDEXAMPLE', secretAccessKey: 'example-secret' })
                    })
                    emailService.sesTransport = sesTransportFor(ses, { credentials: () => credentials })

                    const { first, second } = await inOneAdmission([pdf.metadata, logo.metadata], async () => {
                        const first = await emailService.executeSendEmail(invocation)
                        bucket.answer = 'refuse'
                        if (credentialsArrive) {
                            setTimeout(() => {
                                bucket.answer = 'pass'
                                giveCredentials()
                            }, 300)
                        }
                        return { first, second: await emailService.executeSendEmail(invocation) }
                    })

                    expect(outcomeOf(first)).toEqual(retriedLoad)
                    expect(outcomeOf(second)).toEqual(expected)
                    expect(deliveredTo(ses, recipient)).toEqual(inbox())
                }
            )

            it.each([
                [
                    'the bucket does not answer past the deadline',
                    () => {
                        bucket.answer = 'hold'
                    },
                ],
                [
                    'the SES client never gets its credentials past the deadline',
                    (emailService: EmailService) => {
                        emailService.sesTransport = sesTransportFor(ses, {
                            credentials: () => new Promise<never>(() => {}),
                        })
                    },
                ],
            ])(
                'when %s, retries the send later and delivers it with its files once',
                async (_name, fault: (emailService: EmailService) => void) => {
                    const emailService = sender({ attachmentSendDeadlineMs: 1000 })
                    const ownTransport = emailService.sesTransport
                    fault(emailService)

                    const retry = await emailService.executeSendEmail(invocation)
                    expect({
                        finished: retry.finished,
                        error: retry.error,
                        retryLater: retry.invocation.queueScheduledAt!.toMillis() > Date.now(),
                        delivered: deliveredTo(ses, recipient),
                    }).toEqual({ finished: false, error: undefined, retryLater: true, delivered: [] })

                    bucket.answer = 'pass'
                    ses.failWith(null)
                    emailService.sesTransport = ownTransport
                    const result = await emailService.executeSendEmail(retry.invocation)

                    expect(result.error).toBeUndefined()
                    expect(result.finished).toBe(true)
                    expect(deliveredTo(ses, recipient)).toEqual([
                        { to: [expect.stringContaining(recipient)], attachments: deliveredFiles.map((file) => file()) },
                    ])
                }
            )

            const sendKinds = {
                'a workflow email with files': { files: true, transactional: false },
                'a workflow email': { files: false, transactional: false },
                'a transactional email': { files: false, transactional: true },
            }
            type SendKind = keyof typeof sendKinds
            const sendAs = (kind: SendKind): void => {
                if (!sendKinds[kind].files) {
                    send([])
                }
                if (sendKinds[kind].transactional) {
                    sendAsTransactionalEmail()
                }
            }
            const attachmentsOf = (kind: SendKind): ReturnType<(typeof deliveredFiles)[number]>[] =>
                sendKinds[kind].files ? deliveredFiles.map((file) => file()) : []
            const statusesOf = (kind: SendKind, status: Record<string, any>): Record<string, any>[] =>
                sendKinds[kind].transactional ? [status] : []
            const eachSendKind = <Row extends readonly unknown[]>(
                rows: Row[],
                appliesTo: (row: Row, kind: SendKind) => boolean = () => true
            ): [SendKind, ...Row][] =>
                rows.flatMap((row) =>
                    (Object.keys(sendKinds) as SendKind[])
                        .filter((kind) => appliesTo(row, kind))
                        .map((kind): [SendKind, ...Row] => [kind, ...row])
                )

            it.each(
                eachSendKind<[string, (emailService: EmailService) => void]>([
                    [
                        'SES refuses the connection',
                        (emailService) => {
                            emailService.sesTransport = sesTransportFor({ endpoint: ENDPOINT_THAT_REFUSES_CONNECTIONS })
                        },
                    ],
                    [
                        'the SES client gets no credentials',
                        (emailService) => {
                            emailService.sesTransport = sesTransportFor(ses, {
                                credentials: () => Promise.reject(new Error('the credential provider failed')),
                            })
                        },
                    ],
                ])
            )('retries %s later and SES accepts it once, when %s', async (kind, _name, fault) => {
                sendAs(kind)
                const emailService = sender()
                const ownTransport = emailService.sesTransport
                fault(emailService)

                const retry = await emailService.executeSendEmail(invocation)
                expect({
                    finished: retry.finished,
                    error: retry.error,
                    retryLater: retry.invocation.queueScheduledAt!.toMillis() > Date.now(),
                    delivered: deliveredTo(ses, recipient),
                }).toEqual({ finished: false, error: undefined, retryLater: true, delivered: [] })

                emailService.sesTransport = ownTransport
                const result = await emailService.executeSendEmail(retry.invocation)

                expect({
                    finished: result.finished,
                    error: result.error,
                    delivered: deliveredTo(ses, recipient),
                    statuses: await recordedEmailStatuses(),
                }).toEqual({
                    finished: true,
                    error: undefined,
                    delivered: [{ to: [expect.stringContaining(recipient)], attachments: attachmentsOf(kind) }],
                    statuses: statusesOf(kind, expect.objectContaining({ status: 'sent' })),
                })
            })

            it.each(
                eachSendKind<[string, FakeSesFault, number]>(
                    [
                        ['SES receives the request and does not answer past the deadline', 'no-answer', 0],
                        ['SES answers 200 and its body stalls past the deadline', 'stalled-body', 0],
                        ['the connection drops after the request went out', 'drop-connection', 0],
                        [
                            'SES records the email and answers 500',
                            { acceptedThen: { status: 500, type: 'InternalFailure', message: 'Internal failure' } },
                            1,
                        ],
                        ['SES records the email and drops the connection', 'accept-then-drop-connection', 1],
                        [
                            'SES answers 500 without recording the email',
                            { status: 500, type: 'InternalFailure', message: 'Internal failure' },
                            0,
                        ],
                    ],
                    ([, fault], kind) => sendKinds[kind].files || (fault !== 'no-answer' && fault !== 'stalled-body')
                )
            )(
                'fails %s without a retry when %s once, because SES may have sent it',
                async (kind, _name, fault, timesSesRecordedIt) => {
                    sendAs(kind)
                    const emailService = sender({ attachmentSendDeadlineMs: 1000 })
                    ses.failOnce(fault)
                    const labels = { result: 'may_have_sent' }
                    const before = await metricValue('cdp_ses_send_results_total', labels)

                    const result = await emailService.executeSendEmail(invocation)

                    expect({
                        finished: result.finished,
                        error: result.error,
                        failed: result.metrics.some((metric) => metric.metric_name === 'email_failed'),
                        timesSesRecordedIt: deliveredTo(ses, recipient).length,
                        countedAsMayHaveSent: (await metricValue('cdp_ses_send_results_total', labels)) - before,
                        statuses: await recordedEmailStatuses(),
                    }).toEqual({
                        finished: true,
                        error: expect.stringMatching(/^Failed to send email via SES: /),
                        failed: true,
                        timesSesRecordedIt,
                        countedAsMayHaveSent: 1,
                        statuses: statusesOf(kind, failedEmailStatus('provider_error')),
                    })
                }
            )

            const bucketRefuses = (): void => {
                bucket.answer = 'refuse'
            }
            const sesRefusesTheConnection = (emailService: EmailService): void => {
                emailService.sesTransport = sesTransportFor({ endpoint: ENDPOINT_THAT_REFUSES_CONNECTIONS })
            }
            const sesRefusesTheFirstConnection = (emailService: EmailService): void => {
                const endpoint = new URL(ses.endpoint)
                endpoint.hostname = 'ses-refuses-once.example.test'
                lookupAnswers(endpoint.hostname, firstLookupGoesWhereNothingListens())
                emailService.sesTransport = sesTransportFor({ endpoint: endpoint.origin })
            }

            it.each([
                [9, false, 'the bucket does not answer', 'retries once more', bucketRefuses, false, undefined, null],
                [
                    10,
                    false,
                    'the bucket does not answer',
                    'fails as attachment_unavailable',
                    bucketRefuses,
                    true,
                    expect.stringMatching(/^attachment_unavailable: /),
                    'attachment_unavailable',
                ],
                [
                    0,
                    true,
                    'the bucket does not answer',
                    'fails a test send at once as attachment_unavailable',
                    bucketRefuses,
                    true,
                    expect.stringMatching(/^attachment_unavailable: .* after 1 try\./),
                    null,
                ],
                [
                    10,
                    false,
                    'SES refuses the connection',
                    'fails as provider_error',
                    sesRefusesTheConnection,
                    true,
                    expect.stringMatching(/^SES could not be reached /),
                    'provider_error',
                ],
                [
                    10,
                    false,
                    'SES refuses the first connection and accepts the next',
                    'fails as provider_error',
                    sesRefusesTheFirstConnection,
                    true,
                    expect.stringMatching(/^SES could not be reached /),
                    'provider_error',
                ],
            ])(
                'after %s retries (test send: %s), when %s, %s',
                async (retriesSoFar, isTest, _fault, _outcome, fault, finished, error, failedStatusReason) => {
                    sendAsTransactionalEmail()
                    invocation.queueMetadata = { attachmentLoadRetries: retriesSoFar }
                    const emailService = sender()
                    fault(emailService)

                    const result = await emailService.executeSendEmail(invocation, isTest)

                    expect(result.finished).toBe(finished)
                    expect(result.error).toEqual(error)
                    expect(ses.sent).toEqual([])
                    expect(await recordedEmailStatuses()).toEqual(
                        failedStatusReason ? [failedEmailStatus(failedStatusReason)] : []
                    )
                }
            )

            it.each([
                {
                    send: 'a send',
                    retriesSoFar: 0,
                    isTest: false,
                    outcome: { finished: false, error: undefined, retries: 1 },
                },
                {
                    send: 'a send at its retry cap',
                    retriesSoFar: 10,
                    isTest: false,
                    outcome: {
                        finished: true,
                        error: expect.stringMatching(/^attachment_unavailable: .* after 11 tries\./),
                        retries: undefined,
                    },
                },
                {
                    send: 'a test send',
                    retriesSoFar: 0,
                    isTest: true,
                    outcome: {
                        finished: true,
                        error: expect.stringMatching(/^attachment_unavailable: .* after 1 try\./),
                        retries: undefined,
                    },
                },
            ])(
                '$send with files outside any admission downloads nothing, sends nothing and counts the refusal',
                async ({ retriesSoFar, isTest, outcome }) => {
                    sendAsTransactionalEmail()
                    invocation.queueMetadata = { attachmentLoadRetries: retriesSoFar }
                    const refusals = (): Promise<number> =>
                        metricValue('cdp_email_attachments_unadmitted_loads_total', {
                            reason: 'outside_any_admission',
                        })
                    const refusalsBefore = await refusals()

                    const result = await sender({ admits: 'nothing' }).executeSendEmail(invocation, isTest)

                    expect({
                        finished: result.finished,
                        error: result.error,
                        retries: result.invocation.queueMetadata?.attachmentLoadRetries,
                    }).toEqual(outcome)
                    expect({ downloads: bucket.downloads, sent: ses.sent }).toEqual({ downloads: 0, sent: [] })
                    expect(await refusals()).toBe(refusalsBefore + 1)
                }
            )

            it.each([
                ['the bucket does not answer on every try', ['bucket']],
                ['the bucket and the SES connection take turns failing', ['bucket', 'ses']],
            ] as const)(
                'counts the retries across reschedules when %s, and fails the send on the 11th try',
                async (_faults, faults) => {
                    const emailService = sender()
                    const reachableSes = emailService.sesTransport
                    const failTry = (tries: number): void => {
                        const fault = faults[tries % faults.length]
                        bucket.answer = fault === 'bucket' ? 'refuse' : 'pass'
                        emailService.sesTransport =
                            fault === 'ses'
                                ? sesTransportFor({ endpoint: ENDPOINT_THAT_REFUSES_CONNECTIONS })
                                : reachableSes
                    }

                    failTry(0)
                    let result = await emailService.executeSendEmail(invocation)
                    let tries = 1
                    while (!result.finished && tries < 20) {
                        failTry(tries)
                        result = await emailService.executeSendEmail(result.invocation)
                        tries++
                    }

                    expect({ tries, finished: result.finished, error: result.error }).toEqual({
                        tries: 11,
                        finished: true,
                        error: expect.stringMatching(/^attachment_unavailable: .* after 11 tries\./),
                    })
                    expect(ses.sent).toEqual([])
                }
            )

            it.each([
                ['$workflows_email_sent', null],
                [
                    '$workflows_email_failed',
                    { status: 400, type: 'MessageRejected', message: 'Email address is not verified.' },
                ],
            ] as const)('counts the files and their bytes on %s', async (event, sesFault) => {
                await captureEngagementEvents()
                ses.failWith(sesFault)

                const result = await sender().executeSendEmail(invocation)

                expect(result.capturedPostHogEvents).toEqual([
                    expect.objectContaining({
                        event,
                        properties: expect.objectContaining({
                            $email_attachment_count: 2,
                            $email_attachment_bytes: pdf.bytes.length + logo.bytes.length,
                        }),
                    }),
                ])
            })
        })

        type StatusCase = [string, string, boolean, () => void, EmailStatus | null, string | null]
        const statusCases: StatusCase[] = [
            [
                'a transactional email that SES accepts with tracking on',
                TRANSACTIONAL_EMAIL_EVENT,
                false,
                sesAcceptsTracked,
                'sent',
                '',
            ],
            [
                'a transactional email that SES accepts with open and click tracking off',
                TRANSACTIONAL_EMAIL_EVENT,
                false,
                trackingOff,
                'sent',
                'untracked',
            ],
            [
                'a transactional email that SES rejects',
                TRANSACTIONAL_EMAIL_EVENT,
                false,
                sesRejects,
                'failed',
                'provider_error',
            ],
            [
                'a transactional email that SES rejects with tracking off',
                TRANSACTIONAL_EMAIL_EVENT,
                false,
                sesRejectsTrackingOff,
                'failed',
                'provider_error',
            ],
            [
                'a code send that SES accepts with opens on and clicks off',
                TRANSACTIONAL_EMAIL_EVENT,
                false,
                codeSendClicksOff,
                'sent',
                'clicks_untracked',
            ],
            [
                'a code send that SES accepts with opens off',
                TRANSACTIONAL_EMAIL_EVENT,
                false,
                codeSendOpensOff,
                'sent',
                'untracked',
            ],
            [
                'a transactional email skipped for a suspended team',
                TRANSACTIONAL_EMAIL_EVENT,
                false,
                teamSuspended,
                'failed',
                'sending_suspended',
            ],
            [
                'a transactional email skipped for a paused workflow',
                TRANSACTIONAL_EMAIL_EVENT,
                false,
                workflowPaused,
                'failed',
                'sending_paused',
            ],
            [
                'a transactional email skipped for a missing recipient',
                TRANSACTIONAL_EMAIL_EVENT,
                false,
                recipientMissing,
                'failed',
                'missing_recipient',
            ],
            [
                'a transactional email skipped for a suppressed recipient',
                TRANSACTIONAL_EMAIL_EVENT,
                false,
                recipientSuppressed,
                'failed',
                'recipient_suppressed',
            ],
            ['a test send of a transactional email', TRANSACTIONAL_EMAIL_EVENT, true, sesAccepts, null, null],
            [
                'a skipped test send of a transactional email',
                TRANSACTIONAL_EMAIL_EVENT,
                true,
                teamSuspended,
                null,
                null,
            ],
            ['a workflow email that SES accepts', '$pageview', false, sesAccepts, null, null],
            ['a workflow email that SES rejects', '$pageview', false, sesRejects, null, null],
            ['a skipped workflow email', '$pageview', false, recipientSuppressed, null, null],
        ]
        const statusTriggerTime = '2026-01-02T03:04:05.678Z'
        const statusIdKinds: [string, string, string][] = [
            ['a UUIDT id', new UUIDT(Date.UTC(2026, 0, 1, 12, 0, 0, 250)).toString(), '2026-01-01 12:00:00.250000'],
            ['a keyed id', uuidv5('a-key', '6ba7b811-9dad-11d1-80b4-00c04fd430c8'), '2026-01-02 03:04:05.678000'],
        ]

        it.each(
            statusCases.flatMap(([name, ...rest]) =>
                statusIdKinds.map(
                    ([kind, id, createdAt]) => [`${name}, under ${kind}`, ...rest, id, createdAt] as const
                )
            )
        )('records the status of %s', async (_name, triggerEvent, isTest, setup, status, reason, id, createdAt) => {
            pinDate(Date.parse(statusTriggerTime) + 60 * 60 * 1000)
            const kafka = createRecordingIngestionOutputs([EMAIL_STATUS_OUTPUT])
            const emailStatusService = new EmailStatusService(kafka.outputs, { EMAIL_STATUS_ENABLED: true })
            service = createService({}, {}, { emailStatusService })
            invocation.id = id
            invocation.state.globals.event.event = triggerEvent
            invocation.state.globals.event.timestamp = statusTriggerTime
            setup()

            await service.executeSendEmail(invocation, isTest)
            await emailStatusService.flush()

            const rows = kafka.produced(EMAIL_STATUS_OUTPUT)
            const sendingDomain = status === 'sent' || reason === 'provider_error' ? 'posthog-test.com' : ''
            expect(rows).toEqual(
                status
                    ? [
                          expect.objectContaining({
                              team_id: team.id,
                              message_id: id,
                              status,
                              reason,
                              sending_domain: sendingDomain,
                              created_at: createdAt,
                          }),
                      ]
                    : []
            )
            expect(rows.filter((row) => row.status === 'failed' && 'provider_message_id' in row)).toEqual([])
        })

        const skipGates = {
            'a suspended team': () =>
                hub.postgres.query(
                    PostgresUse.COMMON_WRITE,
                    `INSERT INTO workflows_teamworkflowsconfig
                        (team_id, capture_workflows_engagement_events, email_tracking_consent_mode,
                         email_sending_suspended_at, email_sending_suspension_reason)
                     VALUES ($1, false, 'off', now(), 'testing the skip outcome')
                     ON CONFLICT (team_id) DO UPDATE SET email_sending_suspended_at = now()`,
                    [team.id],
                    'test-suspend-email-sending'
                ),
            'a paused workflow': () => workflowPaused(),
            'a missing recipient': () => recipientMissing(),
            'a suppressed recipient': () =>
                new EmailSuppressionService(hub.postgres, emailSuppressionConfigFromEnv()).recordHardBounces(team.id, [
                    'test@example.com',
                ]),
        }

        it.each([
            ['a suspended team', 'warn'],
            ['a paused workflow', 'error'],
            ['a missing recipient', 'warn'],
            ['a suppressed recipient', 'info'],
        ] as const)('logs the skip for %s at %s level', async (gate, logLevel) => {
            await skipGates[gate]()

            const result = await service.executeSendEmail(invocation)

            const skipLog = result.logs.find((log) => log.message === result.emailSendResult?.reason)
            expect(skipLog?.level).toBe(logLevel)
        })

        it.each([
            ['a suspended team', false],
            ['a paused workflow', true],
            ['a missing recipient', true],
            ['a suppressed recipient', false],
        ] as const)('%s sets the skipped flag to %s', async (gate, skipped) => {
            await skipGates[gate]()

            const result = await service.executeSendEmail(invocation)

            expect(result.skipped ?? false).toBe(skipped)
        })

        it('records a send-time metric for normal sends but not for test sends', async () => {
            const normal = await service.executeSendEmail(invocation)
            expect(normal.metrics.map((m) => m.metric_name)).toContain('email_sent')

            const testSend = await service.executeSendEmail(invocation, true)
            expect(testSend.metrics).toEqual([])
        })

        describe('suppression enforcement at send time', () => {
            // Guards the "email hog function destination bypasses shouldSkipAction, so suppression
            // isn't enforced on that path" gap. executeSendEmail is the single choke point every
            // outbound send goes through — the suppression check has to live here so it can't be
            // skipped just by choosing a different upstream code path.
            it('does not call SES when the recipient is on the suppression list', async () => {
                const isSuppressedSpy = jest
                    .spyOn(service['emailSuppressionService'], 'isSuppressed')
                    .mockResolvedValue(true)

                const result = await service.executeSendEmail(invocation)

                expect(isSuppressedSpy).toHaveBeenCalled()
                expect(ses.sent).toEqual([])
                expect(result.metrics.map((m) => m.metric_name)).toContain('email_suppressed')
                expect(result.metrics.map((m) => m.metric_name)).not.toContain('email_sent')
            })

            it('moves the first deliverable cc address to To when the To address is suppressed', async () => {
                const suppressed = new Set(['test@example.com', 'cc-bounced@example.com', 'bcc-bounced@example.com'])
                jest.spyOn(service['emailSuppressionService'], 'isSuppressed').mockImplementation((_teamId, email) =>
                    Promise.resolve(suppressed.has(email))
                )
                invocation.queueParameters = createEmailParams({
                    from: { integrationId: 1 },
                    cc: '"Bounced" <cc-bounced@example.com>, cc-1@example.com, cc-2@example.com',
                    bcc: 'bcc-bounced@example.com',
                })

                const result = await service.executeSendEmail(invocation)

                const [sent] = ses.sent
                expect(sent).toMatchObject({ to: ['cc-1@example.com'], cc: ['cc-2@example.com'], bcc: undefined })
                expect(result.metrics.map((m) => m.metric_name)).toContain('email_sent')
                expect(result.logs.map((l) => l.message).join(' ')).toContain(
                    'test@example.com, cc-bounced@example.com, bcc-bounced@example.com'
                )
            })

            it.each([
                { isTest: false, priorAttempts: undefined, attempt: 1, minDelayMs: 30_000, maxDelayMs: 60_000 },
                { isTest: false, priorAttempts: 3, attempt: 4, minDelayMs: 240_000, maxDelayMs: 480_000 },
                { isTest: false, priorAttempts: 20, attempt: 21, minDelayMs: 3_600_000, maxDelayMs: 3_600_000 },
                { isTest: true, priorAttempts: undefined, attempt: undefined, minDelayMs: 0, maxDelayMs: 0 },
            ])(
                'holds or fails the email when the suppression list cannot be read (isTest: $isTest, prior attempts: $priorAttempts)',
                async ({ isTest, priorAttempts, attempt, minDelayMs, maxDelayMs }) => {
                    const query = hub.postgres.query.bind(hub.postgres)
                    jest.spyOn(hub.postgres, 'query').mockImplementation((target, sql, values, tag) =>
                        tag === 'loadSuppressed'
                            ? Promise.reject(new Error('column "hard_bounced_at" does not exist'))
                            : query(target, sql, values, tag)
                    )
                    const held = { ...invocation, queueMetadata: { suppressionLookupAttempts: priorAttempts } }

                    const before = Date.now()
                    const result = await service.executeSendEmail(held, isTest)
                    const after = Date.now()

                    expect(ses.sent).toEqual([])
                    expect(result.metrics).toEqual([])
                    if (isTest) {
                        expect(result.finished).toBe(true)
                        expect(result.error).toBe('Could not check the suppression list')
                        return
                    }
                    expect(result.error).toBeUndefined()
                    expect(result.finished).toBe(false)
                    expect(result.invocation.queueMetadata?.suppressionLookupAttempts).toBe(attempt)
                    expect(result.invocation.queueScheduledAt!.toMillis()).toBeGreaterThanOrEqual(before + minDelayMs)
                    expect(result.invocation.queueScheduledAt!.toMillis()).toBeLessThanOrEqual(after + maxDelayMs)
                    expect(result.invocation.queueParameters).toEqual(invocation.queueParameters)
                }
            )

            it('calls SES when the recipient is not suppressed', async () => {
                jest.spyOn(service['emailSuppressionService'], 'isSuppressed').mockResolvedValue(false)

                const result = await service.executeSendEmail(invocation)

                expect(ses.sent).toHaveLength(1)
                expect(result.metrics.map((m) => m.metric_name)).toContain('email_sent')
            })
        })

        // A person without an email property renders an empty `to`. Counting that as email_failed
        // lets one project's data trip the platform send failure rate alert.
        it.each([
            ['an empty string', ''],
            ['only whitespace', '   '],
            ['no value', undefined],
        ])('skips the send without SES or email_failed when the recipient is %s', async (_label, email) => {
            invocation.queueParameters = createEmailParams({
                from: { integrationId: 1 },
                to: { email: email as string, name: 'Test User' },
            })

            const result = await service.executeSendEmail(invocation)

            expect(ses.sent).toEqual([])
            expect(result.error).toBeUndefined()
            expect(result.metrics.map((m) => m.metric_name)).toEqual(['email_missing_recipient'])
            expect(result.skipped).toBe(true)
            expect(result.emailSendResult).toEqual({
                status: 'skipped',
                reason: expect.stringContaining('the recipient has no email address'),
            })
            expect(invocation.state.vmState?.stack).toEqual([{ success: false }])
        })

        it.each([
            ['a workflow send', true, false, 1],
            ['a workflow test send', true, true, 0],
            ['a hog function send', false, false, 0],
        ])(
            'reports a missing recipient as a blocked send only for a real workflow send: %s',
            async (_name, fromWorkflow, isTest, reports) => {
                invocation.queueParameters = createEmailParams({
                    from: { integrationId: 1 },
                    to: { email: '', name: 'Test User' },
                })
                const sentInvocation = fromWorkflow
                    ? { ...invocation, hogFlow: new FixtureHogFlowBuilder().withTeamId(team.id).build() }
                    : invocation

                await service.executeSendEmail(sentInvocation, isTest)

                expect(await settledActivationEvents()).toEqual(
                    Array(reports).fill({
                        team: team.uuid,
                        event: 'workflows send blocked',
                        properties: {
                            reason: 'missing_recipient',
                            channel: 'email',
                            workflow_id: invocation.functionId,
                        },
                    })
                )
            }
        )

        describe('workflows message sent', () => {
            let memberEmail: string
            const workflowSend = () => ({
                ...invocation,
                hogFlow: new FixtureHogFlowBuilder().withTeamId(team.id).build(),
            })
            const messageSent = (recipientOutsideOrg: boolean) => ({
                team: team.uuid,
                event: 'workflows message sent',
                properties: {
                    workflow_id: invocation.functionId,
                    channel: 'email',
                    recipient_outside_org: recipientOutsideOrg,
                },
            })

            const droppedEmailReports = async (): Promise<number> =>
                (await register.getSingleMetric('cdp_workflows_activation_email_reports_dropped')?.get())?.values[0]
                    ?.value ?? 0

            beforeEach(async () => {
                const members = await hub.postgres.query<{ email: string }>(
                    PostgresUse.COMMON_READ,
                    'SELECT email FROM posthog_user JOIN posthog_organizationmembership ON posthog_user.id = posthog_organizationmembership.user_id WHERE organization_id = $1',
                    [team.organization_id],
                    'testOrganizationMemberEmail'
                )
                memberEmail = members.rows[0].email
            })

            it.each([
                ['an outside recipient', () => ({ to: 'outsider@example.com' }), true],
                ['only organization members in another case', () => ({ to: memberEmail.toUpperCase() }), false],
                ['an outside cc', () => ({ to: memberEmail, cc: 'Outsider <outsider@example.com>' }), true],
                ['an outside bcc', () => ({ to: memberEmail, bcc: 'outsider@example.com' }), true],
                [
                    'a suppressed outside recipient replaced by a member',
                    () => ({ to: 'bounced@example.com', cc: memberEmail, suppressed: 'bounced@example.com' }),
                    false,
                ],
                [
                    'a member stored with a quoted local part',
                    () => ({
                        to: `"Quoted Member ${team.id}"@example.com`,
                        storedMemberEmail: `"quoted member ${team.id}"@example.com`,
                    }),
                    false,
                ],
                [
                    'a member cc whose quoted local part holds angle brackets',
                    () => ({
                        to: `"member<${team.id}>"@example.com`,
                        cc: `"member<${team.id}>"@example.com`,
                        storedMemberEmail: `"member<${team.id}>"@example.com`,
                    }),
                    false,
                ],
            ])('reports an accepted workflow email to %s', async (_name, recipients, recipientOutsideOrg) => {
                const { to, cc, bcc, suppressed, storedMemberEmail } = {
                    cc: undefined,
                    bcc: undefined,
                    suppressed: undefined,
                    storedMemberEmail: undefined,
                    ...recipients(),
                }
                if (storedMemberEmail) {
                    await hub.postgres.query(
                        PostgresUse.COMMON_WRITE,
                        'UPDATE posthog_user SET email = $1 WHERE email = $2',
                        [storedMemberEmail, memberEmail],
                        'testStoreQuotedMemberEmail'
                    )
                }
                if (suppressed) {
                    await service['emailSuppressionService'].recordHardBounces(team.id, [suppressed])
                }
                invocation.queueParameters = createEmailParams({
                    from: { integrationId: 1 },
                    to: { email: to, name: 'Recipient' },
                    cc,
                    bcc,
                })

                const result = await service.executeSendEmail(workflowSend())

                expect(result.emailSendResult).toEqual({ status: 'accepted' })
                await waitForExpect(() => expect(activationEvents()).toEqual([messageSent(recipientOutsideOrg)]))
            })

            it.each([
                ['a workflow test send', true, true, undefined],
                ['a hog function send', false, false, undefined],
                [
                    'a workflow send the provider rejected',
                    true,
                    false,
                    { status: 400, type: 'MessageRejected', message: 'Email address is not verified' },
                ],
            ])('reports nothing for %s', async (_name, fromWorkflow, isTest, fault) => {
                if (fault) {
                    ses.failWith(fault)
                }
                invocation.queueParameters = createEmailParams({
                    from: { integrationId: 1 },
                    to: { email: 'outsider@example.com', name: 'Recipient' },
                })

                await service.executeSendEmail(fromWorkflow ? workflowSend() : invocation, isTest)
                ses.failWith(null)
                invocation.queueParameters = createEmailParams({
                    from: { integrationId: 1 },
                    to: { email: memberEmail, name: 'Member' },
                })
                await service.executeSendEmail(workflowSend())

                await waitForExpect(() => expect(activationEvents()).toEqual([messageSent(false)]))
            })

            it('reports no email sent beyond the pending limit while member reads are in flight', async () => {
                const droppedBefore = await droppedEmailReports()
                const pending = Array.from({ length: MAX_PENDING_EMAIL_REPORTS }, (_, index) =>
                    workflowsActivationReporter.reportEmailSent(team.id, `flow-${index}`, [memberEmail])
                )
                const overLimit = workflowsActivationReporter.reportEmailSent(team.id, 'flow-over-limit', [
                    'outsider@example.com',
                ])
                await Promise.all([...pending, overLimit])

                expect(await settledActivationEvents()).toEqual([
                    {
                        team: team.uuid,
                        event: 'workflows message sent',
                        properties: { workflow_id: 'flow-0', channel: 'email', recipient_outside_org: false },
                    },
                ])
                expect(await droppedEmailReports()).toBe(droppedBefore + 1)
            })

            it('reports no email sent for a minute after the organization members cannot be read', async () => {
                let membersUnreadable = true
                const membersDb = await postgresThatDropsConnections(hub.DATABASE_URL, () => membersUnreadable)
                const reporter = new WorkflowsActivationReporter(hub.teamManager, membersDb.postgres, analytics.client)
                jest.useFakeTimers({
                    now: Date.now(),
                    doNotFake: [
                        'nextTick',
                        'queueMicrotask',
                        'setImmediate',
                        'clearImmediate',
                        'setTimeout',
                        'clearTimeout',
                        'setInterval',
                        'clearInterval',
                        'hrtime',
                        'performance',
                    ],
                })
                try {
                    await reporter.reportEmailSent(team.id, 'flow-unreadable', ['outsider@example.com'])
                    membersUnreadable = false
                    await reporter.reportEmailSent(team.id, 'flow-paused', ['outsider@example.com'])
                    jest.setSystemTime(Date.now() + 60_000)
                    await reporter.reportEmailSent(team.id, 'flow-recovered', [memberEmail])
                } finally {
                    jest.useRealTimers()
                    await membersDb.close()
                }

                expect(await settledActivationEvents()).toEqual([
                    {
                        team: team.uuid,
                        event: 'workflows message sent',
                        properties: { workflow_id: 'flow-recovered', channel: 'email', recipient_outside_org: false },
                    },
                ])
            })
        })

        describe('SES tenant attribution', () => {
            it('attributes the send to the team tenant', async () => {
                const result = await service.executeSendEmail(invocation)

                expect(result.error).toBeUndefined()
                const [sent] = ses.sent
                expect(sent.tenant).toEqual(`team-${team.id}`)
            })

            it('attributes test-panel sends too — they are real SES sends', async () => {
                const result = await service.executeSendEmail(invocation, true)

                expect(result.error).toBeUndefined()
                const [sent] = ses.sent
                expect(sent.tenant).toEqual(`team-${team.id}`)
            })
        })

        describe('team suspension enforcement at send time', () => {
            // Guards both suspension switches: while a team is suspended, no send path may
            // reach SES — including editor test sends, which count against the tenant too.
            // These write a real config row so they also cover the service's SELECT; mocking
            // getEmailSendingSuspension would pass with the column missing from the query.
            const suspendTeam = async (): Promise<void> => {
                await hub.postgres.query(
                    PostgresUse.COMMON_WRITE,
                    `INSERT INTO workflows_teamworkflowsconfig
                        (team_id, capture_workflows_engagement_events, email_tracking_consent_mode,
                         email_sending_suspended_at, email_sending_suspension_reason)
                     VALUES ($1, false, 'off', now(), 'testing suspension')
                     ON CONFLICT (team_id) DO UPDATE SET email_sending_suspended_at = now()`,
                    [team.id],
                    'test-suspend-email-sending'
                )
            }

            it('does not call SES while the team is suspended and records email_suspended', async () => {
                await suspendTeam()

                const result = await service.executeSendEmail(invocation)

                expect(ses.sent).toEqual([])
                expect(result.metrics.map((m) => m.metric_name)).toEqual(['email_suspended'])
                expect(result.emailSendResult).toEqual({
                    status: 'skipped',
                    reason: 'Skipping send: email sending is suspended for this project. Contact support to get sending re-enabled.',
                })
                expect(invocation.state.vmState?.stack).toEqual([{ success: false }])
            })

            it('blocks editor test sends while suspended without recording metrics', async () => {
                await suspendTeam()

                const result = await service.executeSendEmail(invocation, true)

                expect(ses.sent).toEqual([])
                expect(result.metrics).toEqual([])
            })

            // A per-workflow pause holds one workflow's email while the rest of the project keeps
            // sending. Same choke point as the team switch above, so no upstream route bypasses it.
            it('does not call SES while the workflow is paused and records email_paused', async () => {
                invocation.hogFunction.metadata = {
                    email_sending_paused_at: '2026-01-01T00:00:00Z',
                    email_sending_paused_reason: 'Spam complaints reached 2% of the 400 emails sent.',
                }

                const result = await service.executeSendEmail(invocation)

                expect(ses.sent).toEqual([])
                expect(result.metrics.map((m) => m.metric_name)).toEqual(['email_paused'])
                expect(result.emailSendResult?.status).toBe('skipped')
                expect(result.emailSendResult?.reason).toContain('Resume it from the workflow page')
                expect(invocation.state.vmState?.stack).toEqual([{ success: false }])
                expect(result.logs.map((l) => l.message).join(' ')).toContain('Spam complaints reached 2%')
                // Flags the skip so the flow-level billing gate charges nothing for a send that never sent.
                expect(result.skipped).toBe(true)
            })

            it('tells a staff-paused workflow to contact support instead of the resume button', async () => {
                invocation.hogFunction.metadata = {
                    email_sending_paused_at: '2026-01-01T00:00:00Z',
                    email_sending_paused_reason:
                        "PostHog staff paused this workflow's email to protect delivery for everyone.",
                    email_sending_paused_by: 'staff',
                }

                const result = await service.executeSendEmail(invocation)

                expect(ses.sent).toEqual([])
                const messages = result.logs.map((l) => l.message).join(' ')
                expect(messages).toContain('Contact support')
                expect(messages).not.toContain('Resume it from the workflow page')
            })

            it('blocks editor test sends while the workflow is paused without recording metrics', async () => {
                invocation.hogFunction.metadata = { email_sending_paused_at: '2026-01-01T00:00:00Z' }

                const result = await service.executeSendEmail(invocation, true)

                expect(ses.sent).toEqual([])
                expect(result.metrics).toEqual([])
            })

            it('sends once the workflow pause is cleared', async () => {
                invocation.hogFunction.metadata = {
                    email_sending_paused_at: null,
                    email_sending_paused_reason: null,
                }

                const result = await service.executeSendEmail(invocation)

                expect(ses.sent).toHaveLength(1)
                expect(result.metrics.map((m) => m.metric_name)).toContain('email_sent')
            })

            const setProviderTenantStatus = async (status: string): Promise<void> => {
                await hub.postgres.query(
                    PostgresUse.COMMON_WRITE,
                    // email_sending_suspension_reason is NOT NULL and its default is Django-side,
                    // not on the column, so a raw INSERT has to supply it.
                    `INSERT INTO workflows_teamworkflowsconfig
                        (team_id, capture_workflows_engagement_events, email_tracking_consent_mode,
                         email_sending_suspension_reason, ses_tenant_sending_status)
                     VALUES ($1, false, 'off', '', $2)
                     ON CONFLICT (team_id) DO UPDATE SET ses_tenant_sending_status = $2`,
                    [team.id, status],
                    'test-set-ses-tenant-sending-status'
                )
            }

            // A paused provider tenant rejects every send, so the send path has to read the stored
            // state. Only DISABLED blocks: REINSTATED is what a tenant the provider has restored
            // reads, so treating any non-ENABLED status as paused would withhold accepted sends.
            it.each([
                ['DISABLED', 0, 'email_suspended'],
                ['REINSTATED', 1, 'email_sent'],
            ])('provider tenant status %s: %i SES calls, records %s', async (status, sesCalls, metricName) => {
                await setProviderTenantStatus(status as string)

                const result = await service.executeSendEmail(invocation)

                expect(ses.sent).toHaveLength(sesCalls as number)
                expect(result.metrics.map((m) => m.metric_name)).toContain(metricName)
            })

            // The send path caches this row for minutes, so a pause that lands after the first read
            // would keep sending — and a reinstatement would keep blocking — until the entry aged
            // out. The provider state sync announces each change to close that window.
            it('picks up a provider status change announced while the config is cached', async () => {
                const configService = new TeamWorkflowsConfigService(hub.postgres, hub.pubSub)
                await setProviderTenantStatus('ENABLED')
                expect(await configService.getEmailSendingSuspension(team.id)).toBeNull()

                await setProviderTenantStatus('DISABLED')

                await waitForExpect(async () => {
                    // Republished every poll: subscribing is asynchronous, so the first publish can
                    // land before this subscriber is listening. Marking for refresh is idempotent.
                    await hub.pubSub.publish('reload-team-workflows-config', JSON.stringify({ teamId: team.id }))
                    expect(await configService.getEmailSendingSuspension(team.id)).toEqual('provider')
                }, 3000)
            })

            // The suspension check fails open. A load that throws would therefore let a suspended team send.
            it.each(INVALID_TEAM_ID_KEYS)(
                'keeps a suspended team blocked when invalid team id %p shares its config load',
                async (key) => {
                    await suspendTeam()
                    const configService = new TeamWorkflowsConfigService(hub.postgres, hub.pubSub)

                    const [suspension, invalidTeamConfig] = await Promise.all([
                        configService.getEmailSendingSuspension(team.id),
                        configService.get(key as unknown as number),
                    ])

                    expect(suspension).toEqual('staff')
                    expect(invalidTeamConfig).toMatchObject({ email_sending_suspended: false })
                }
            )

            it('fails open when the suspension lookup errors', async () => {
                // The config lookup rejecting must never block a legitimate send. Rejects once:
                // the suspension check is the first config read; later reads use the real loader.
                jest.spyOn(service['teamWorkflowsConfigService'], 'get').mockRejectedValueOnce(new Error('pg down'))

                const result = await service.executeSendEmail(invocation)

                expect(ses.sent).toHaveLength(1)
                expect(result.metrics.map((m) => m.metric_name)).toContain('email_sent')
            })
        })

        it('should include cc addresses in SES destination', async () => {
            invocation.queueParameters = createEmailParams({
                from: { integrationId: 1 },
                cc: 'cc1@example.com, cc2@example.com',
            })
            const result = await service.executeSendEmail(invocation)
            expect(result.error).toBeUndefined()
            const [sent] = ses.sent
            expect(sent.cc).toEqual(['cc1@example.com', 'cc2@example.com'])
        })

        it('should include bcc addresses in SES destination', async () => {
            invocation.queueParameters = createEmailParams({
                from: { integrationId: 1 },
                bcc: 'bcc@example.com',
            })
            const result = await service.executeSendEmail(invocation)
            expect(result.error).toBeUndefined()
            const [sent] = ses.sent
            expect(sent.bcc).toEqual(['bcc@example.com'])
        })

        it('should not include cc/bcc in SES destination when not provided', async () => {
            invocation.queueParameters = createEmailParams({
                from: { integrationId: 1 },
            })
            const result = await service.executeSendEmail(invocation)
            expect(result.error).toBeUndefined()
            const [sent] = ses.sent
            expect(sent.cc).toBeUndefined()
            expect(sent.bcc).toBeUndefined()
        })

        it('should not include cc/bcc in SES destination when empty strings', async () => {
            invocation.queueParameters = createEmailParams({
                from: { integrationId: 1 },
                cc: '',
                bcc: '  ',
            })
            const result = await service.executeSendEmail(invocation)
            expect(result.error).toBeUndefined()
            const [sent] = ses.sent
            expect(sent.cc).toBeUndefined()
            expect(sent.bcc).toBeUndefined()
        })

        it('should not include replyTo if not in params', async () => {
            invocation.queueParameters = createEmailParams({
                from: { integrationId: 1 },
            })
            const result = await service.executeSendEmail(invocation)
            expect(result.error).toBeUndefined()
            const [sent] = ses.sent
            expect(sent.replyTo).toBeUndefined()
        })

        it('should include single replyTo address if in params', async () => {
            invocation.queueParameters = createEmailParams({
                from: { integrationId: 1 },
                replyTo: 'Customer Service <reply@example.com>',
            })
            const result = await service.executeSendEmail(invocation)
            expect(result.error).toBeUndefined()
            const [sent] = ses.sent
            expect(sent.replyTo).toEqual(['Customer Service <reply@example.com>'])
        })

        it('should split multiple comma-separated replyTo addresses', async () => {
            invocation.queueParameters = createEmailParams({
                from: { integrationId: 1 },
                replyTo: 'reply1@example.com, reply2@example.com, Customer Service <reply3@example.com>',
            })
            const result = await service.executeSendEmail(invocation)
            expect(result.error).toBeUndefined()
            const [sent] = ses.sent
            expect(sent.replyTo).toEqual([
                'reply1@example.com',
                'reply2@example.com',
                'Customer Service <reply3@example.com>',
            ])
        })

        it.each([
            ['uses the sender default when the step has none', undefined, ['support@posthog-test.com']],
            ['uses the sender default when the step has no parsed addresses', ' , ', ['support@posthog-test.com']],
            ['keeps the step reply-to over the sender default', 'step@example.com', ['step@example.com']],
        ])('%s', async (_, replyTo, expected) => {
            await insertIntegration(hub.postgres, team.id, {
                id: getIntegrationId(2),
                kind: 'email',
                config: {
                    email: 'sender@posthog-test.com',
                    name: 'Test User',
                    domain: 'posthog-test.com',
                    verified: true,
                    provider: 'ses',
                    reply_to: 'support@posthog-test.com',
                },
            })
            invocation.queueParameters = createEmailParams({ from: { integrationId: 2 }, replyTo })
            const result = await service.executeSendEmail(invocation)
            expect(result.error).toBeUndefined()
            const [sent] = ses.sent
            expect(sent.replyTo).toEqual(expected)
        })

        it.each([
            [
                'text only',
                { html: '', text: 'Hello, this is a plain text email.' },
                'another team',
                { text: 'Hello, this is a plain text email.', html: undefined, charsets: { text: 'UTF-8' } },
            ],
            [
                'html only, no text',
                { html: '<p>Hello</p>', text: undefined },
                'this team',
                { text: 'Hello', html: expect.any(String), charsets: { text: 'UTF-8' } },
            ],
            [
                'html only, empty text',
                { html: '<p>Your code is <b>482913</b></p><a href="https://example.com/help">Help</a>', text: '' },
                'this team',
                {
                    text: 'Your code is 482913\n\nHelp (https://example.com/help)',
                    html: expect.any(String),
                    charsets: { text: 'UTF-8' },
                },
            ],
            [
                'html and text, from a team on the text part list',
                { html: '<p>Hello</p>', text: 'Your own text' },
                'this team',
                { text: 'Your own text', html: expect.any(String), charsets: { text: 'UTF-8' } },
            ],
            [
                'html only, from a team not on the text part list',
                { html: '<p>Hello</p>', text: undefined },
                'another team',
                { text: undefined, html: expect.any(String), charsets: { text: undefined } },
            ],
            [
                'html only, with every team on the text part list',
                { html: '<p>Hello</p>', text: undefined },
                'every team',
                { text: 'Hello', html: expect.any(String), charsets: { text: 'UTF-8' } },
            ],
            [
                'html only, with the default text part list',
                { html: '<p>Hello</p>', text: undefined },
                'default',
                { text: undefined, html: expect.any(String), charsets: { text: undefined } },
            ],
        ])('sends a part for each kind of content: %s', async (_name, content, listed, expectedParts) => {
            invocation.hogFunction.metadata = { message_category_type: 'transactional' }
            invocation.queueParameters = CyclotronInvocationQueueParametersEmailSchema.parse(
                createEmailParams({ from: { integrationId: 1 }, ...content })
            )
            const textPartTeams = {
                'this team': String(team.id),
                'another team': String(team.id + 1),
                'every team': '*',
                default: hub.CDP_EMAIL_TEXT_PART_TEAMS,
            }[listed]
            const result = await createService({ textPartTeams }).executeSendEmail(invocation)
            expect(result.error).toBeUndefined()
            const [sent] = ses.sent
            expect(sent).toMatchObject(expectedParts)
        })

        it.each([
            ['this team', () => String(team.id), 'width: 100%;max-width: 560px;'],
            ['another team', () => String(team.id + 1), 'max-width: 320px;min-width: 560px;'],
        ])('sends Unlayer columns that fit the screen only to listed teams: %s', async (_name, teams, columnStyle) => {
            invocation.queueParameters = createEmailParams({
                from: { integrationId: 1 },
                html: '<div class="u-col u-col-100" style="max-width: 320px;min-width: 560px;display: table-cell;">Hi</div>',
            })
            const result = await createService({ fluidColumnsTeams: teams() }).executeSendEmail(invocation)
            expect(result.error).toBeUndefined()
            const [sent] = ses.sent
            expect(sent.html).toContain(`style="${columnStyle}display: table-cell;"`)
        })

        it('should not include preheader span if not in params', async () => {
            invocation.queueParameters = createEmailParams({
                from: { integrationId: 1 },
                html: '<tbody>Test email content</tbody>',
            })
            const result = await service.executeSendEmail(invocation)
            expect(result.error).toBeUndefined()
            const [sent] = ses.sent
            const htmlData = sent.html
            expect(htmlData).not.toContain('mso-hide:all')
        })

        it.each([
            [
                'a document',
                '<html><body class="email"><table><tbody><tr><td>Hi</td></tr></tbody></table></body></html>',
                /^<html><body class="email"><span style=".*">This is a preview text<\/span><table>/,
            ],
            ['a fragment without tbody', '<p>Hi</p>', /^<span style=".*">This is a preview text<\/span><p>Hi<\/p>$/],
        ])('should include preheader at the start of the body of %s', async (_name, html, expected) => {
            invocation.queueParameters = createEmailParams({
                from: { integrationId: 1 },
                html,
                preheader: 'This is a preview text',
            })
            const result = await service.executeSendEmail(invocation)
            expect(result.error).toBeUndefined()
            const [sent] = ses.sent
            expect(sent.html).toMatch(expected)
        })

        it.each([
            { name: 'a hog function send', fromHogFlow: false, parentRunId: null, expectedSource: {} },
            {
                name: 'a workflow send',
                fromHogFlow: true,
                parentRunId: null,
                expectedSource: {
                    app_source_id: 'function-1',
                    instance_id: 'action-email',
                    workflow_id: 'function-1',
                    invocation_id: 'invocation-1',
                    workflow_version: 4,
                },
            },
            {
                name: 'a broadcast send',
                fromHogFlow: true,
                parentRunId: 'batch-run-1',
                expectedSource: {
                    app_source_id: 'batch-run-1',
                    instance_id: 'action-email',
                    workflow_id: 'function-1',
                    invocation_id: 'invocation-1',
                    workflow_version: 4,
                },
            },
        ])(
            'includes unsubscribe headers for $name, attributed to the email it came from',
            async ({ fromHogFlow, parentRunId, expectedSource }) => {
                invocation.hogFunction.metadata = { message_category_type: 'marketing' }
                if (fromHogFlow) {
                    Object.assign(invocation, { hogFlow: { id: 'function-1', version: 1 }, parentRunId })
                    invocation.state.actionId = 'action-email'
                    invocation.state.renderedWorkflowVersion = 4
                }
                const result = await service.executeSendEmail(invocation)
                expect(result.error).toBeUndefined()
                const [sent] = ses.sent
                expect(sent.headers).toEqual(
                    expect.objectContaining({
                        'List-Unsubscribe': expect.any(String),
                        'List-Unsubscribe-Post': expect.any(String),
                    })
                )
                const token = sent.headers['List-Unsubscribe'].match(/messaging-preferences\/([^/]+)\//)![1]
                const validated = new RecipientTokensService(
                    hub.ENCRYPTION_SALT_KEYS,
                    hub.SITE_URL
                ).validatePreferencesToken(token)
                expect(validated).toEqual({
                    valid: true,
                    team_id: team.id,
                    identifier: 'test@example.com',
                    ...expectedSource,
                })
            }
        )

        it('drops the run claims when they would push List-Unsubscribe past the SES header limit', async () => {
            const flowId = '0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b'
            const actionId = 'action_email_0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5c'
            const longAddress = `${'a'.repeat(64)}@${'b'.repeat(63)}.${'c'.repeat(63)}.example.com`
            invocation.hogFunction.metadata = { message_category_type: 'marketing' }
            invocation.queueParameters = createEmailParams({
                from: { integrationId: 1 },
                to: { email: longAddress, name: 'Test User' },
            })
            Object.assign(invocation, {
                id: '0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5d',
                functionId: flowId,
                hogFlow: { id: flowId, version: 1 },
                parentRunId: null,
            })
            invocation.state.actionId = actionId
            invocation.state.renderedWorkflowVersion = 17

            const result = await service.executeSendEmail(invocation)

            expect(result.error).toBeUndefined()
            const unsubscribeValue = ses.sent[0].headers['List-Unsubscribe']
            expect(unsubscribeValue.length).toBeLessThanOrEqual(870)
            const token = unsubscribeValue.match(/messaging-preferences\/([^/]+)\//)![1]
            expect(
                new RecipientTokensService(hub.ENCRYPTION_SALT_KEYS, hub.SITE_URL).validatePreferencesToken(token)
            ).toEqual({
                valid: true,
                team_id: team.id,
                identifier: longAddress,
                app_source_id: flowId,
                instance_id: actionId,
            })
        })

        it('should not include unsubscribe headers for transactional emails (but tracking-code header is still set)', async () => {
            invocation.hogFunction.metadata = { message_category_type: 'transactional' }
            const result = await service.executeSendEmail(invocation)
            expect(result.error).toBeUndefined()
            const [sent] = ses.sent
            const headerNames = Object.keys(sent.headers)
            expect(headerNames).not.toContain('List-Unsubscribe')
            expect(headerNames).not.toContain('List-Unsubscribe-Post')
            expect(headerNames).toContain('X-PostHog-Tracking-Code')
        })

        it.each(['transactional', 'marketing'])(
            'marks a %s send as auto-generated so autoresponders do not answer it',
            async (categoryType) => {
                // Without this an autoresponder answers the workflow, and when the address it
                // answers is a support inbox the reply re-enters the same workflow as a new ticket.
                invocation.hogFunction.metadata = { message_category_type: categoryType }
                const result = await service.executeSendEmail(invocation)
                expect(result.error).toBeUndefined()
                const [sent] = ses.sent
                expect(sent.headers['Auto-Submitted']).toEqual('auto-generated')
            }
        )

        it('threads a reply under a long thread, keeping its root and newest IDs within the SES header limit', async () => {
            const ids = Array.from({ length: 30 }, (_, i) => `<message-${String(i).padStart(2, '0')}@mail.example.com>`)
            invocation.queueParameters = createEmailParams({
                from: { integrationId: 1 },
                thread: { inReplyTo: ids[29], references: ids },
            })

            const result = await service.executeSendEmail(invocation)

            expect(result.error).toBeUndefined()
            const [sent] = ses.sent
            expect(sent.headers['In-Reply-To']).toEqual(ids[29])
            const references = sent.headers['References'].split(' ')
            expect(sent.headers['References'].length).toBeLessThanOrEqual(870)
            expect(references[0]).toEqual(ids[0])
            expect(references.slice(1)).toEqual(ids.slice(30 - references.length + 1))
            expect(references.length).toBeLessThan(ids.length)
        })

        it.each([
            [[], '<parent@mail.example.com>'],
            [['<root@mail.example.com>'], '<root@mail.example.com> <parent@mail.example.com>'],
            [
                ['<root@mail.example.com>', '<parent@mail.example.com>', '<other@mail.example.com>'],
                '<root@mail.example.com> <other@mail.example.com> <parent@mail.example.com>',
            ],
        ])('ends References %j with the parent a reply answers', async (references, expected) => {
            invocation.queueParameters = createEmailParams({
                from: { integrationId: 1 },
                thread: { inReplyTo: '<parent@mail.example.com>', references },
            })

            const result = await service.executeSendEmail(invocation)

            expect(result.error).toBeUndefined()
            expect(ses.sent[0].headers['References']).toEqual(expected)
        })

        it('sends the headers a code send set, and keeps the ones the send path owns', async () => {
            invocation.queueParameters = createEmailParams({
                from: { integrationId: 1 },
                thread: { inReplyTo: '<parent@mail.example.com>', references: [] },
                headers: {
                    'X-Entity-Ref-ID': 'order-1',
                    'X-Note': 'a café b',
                    'in-reply-to': '<caller@mail.example.com>',
                },
            })

            const result = await service.executeSendEmail(invocation)

            expect(result.error).toBeUndefined()
            const { headers } = ses.sent[0]
            expect(headers['X-Entity-Ref-ID']).toEqual('order-1')
            expect(headers['X-Note']).toEqual('=?UTF-8?Q?a_caf=C3=A9_b?=')
            expect(headers['In-Reply-To']).toEqual('<parent@mail.example.com>')
            expect(headers['in-reply-to']).toBeUndefined()
            const names = Object.keys(headers)
            expect(names.indexOf('X-PostHog-Tracking-Code')).toBeGreaterThanOrEqual(0)
            expect(names.indexOf('X-PostHog-Tracking-Code')).toBeLessThan(names.indexOf('X-Entity-Ref-ID'))
        })

        it('attaches the X-PostHog-Tracking-Code header carrying the full signed code', async () => {
            // The header is the authoritative tracking-code carrier (the EmailTag is the
            // bounded backwards-compat fallback). It rides on every outbound message,
            // regardless of transactional vs. marketing category.
            invocation.hogFunction.metadata = { message_category_type: 'transactional' }
            const result = await service.executeSendEmail(invocation)
            expect(result.error).toBeUndefined()
            const [sent] = ses.sent
            const trackingCode = sent.headers['X-PostHog-Tracking-Code']
            expect(typeof trackingCode).toBe('string')
            expect(trackingCode.length).toBeGreaterThan(0)
            // The SES EmailTag carries a *different* (shorter, unsigned) code so it stays under the
            // 256-char tag-value limit even when distinct_id is long.
            expect(sent.tags.ph_id).toEqual(expect.any(String))
            expect(sent.tags.ph_id).not.toEqual(trackingCode)
        })

        it.each([
            [
                'carries the signed creation time of a keyed send',
                uuidv5('a-key', '6ba7b811-9dad-11d1-80b4-00c04fd430c8'),
                true,
            ],
            ['carries no creation time for a send whose id holds its time', undefined, false],
        ])('%s, leaving the tracking code as long as before', async (_desc, keyedId, carriesTime) => {
            invocation.hogFunction.metadata = { message_category_type: 'transactional' }
            invocation.state.globals.event.event = TRANSACTIONAL_EMAIL_EVENT
            invocation.state.globals.event.timestamp = '2026-01-02T03:04:05.678Z'
            if (keyedId) {
                invocation.id = keyedId
            }

            const result = await service.executeSendEmail(invocation)

            expect(result.error).toBeUndefined()
            const signer = new EmailTrackingCodeSigner(hub.ENCRYPTION_SALT_KEYS, hub.CDP_EMAIL_TRACKING_URL)
            const headers = ses.sent[0].headers
            expect(signer.verifyMessageCreatedHeaderValue(invocation.id, headers[MESSAGE_CREATED_HEADER_NAME])).toEqual(
                carriesTime ? Date.UTC(2026, 0, 2, 3, 4, 5, 678) : undefined
            )
            expect(headers[MESSAGE_CREATED_HEADER_NAME] !== undefined).toBe(carriesTime)
            // The tracking code keeps master's v2 layout, so its header grows by nothing and older pods still parse it.
            const [payload] = headers['X-PostHog-Tracking-Code'].split('.')
            expect(Buffer.from(payload, 'base64url').toString('utf8')).toMatch(/^v2:[^:]+:/)
            expect(signer.parse(headers['X-PostHog-Tracking-Code'])).toMatchObject({
                invocationId: invocation.id,
                format: 'signed',
            })
        })

        describe('per-send tracking gate (tracking_enabled)', () => {
            // Would be tracked if the gate regressed: has an anchor to rewrite and a </body> to pixel.
            const trackableHtml = '<body>Hi! <a href="https://example.com">Click me</a></body>'

            beforeEach(() => {
                invocation.queueParameters = createEmailParams({ from: { integrationId: 1 }, html: trackableHtml })
                invocation.hogFunction.metadata = { tracking_enabled: false }
            })

            it.each([
                {
                    case: 'delivers tracking-off mail without open or click tracking',
                    trackingEnabled: false,
                    untrackedSet: 'posthog-messaging-untracked',
                    error: undefined,
                    sent: [
                        expect.objectContaining({
                            to: ['"Test User" <test@example.com>'],
                            html: trackableHtml,
                            tracked: false,
                        }),
                    ],
                },
                {
                    case: 'fails tracking-off mail instead of sending it tracked when no untracked set is named',
                    trackingEnabled: false,
                    untrackedSet: '',
                    error: expect.stringContaining('SES_UNTRACKED_CONFIGURATION_SET is empty'),
                    sent: [],
                },
                {
                    case: 'delivers tracked mail when no untracked set is named',
                    trackingEnabled: true,
                    untrackedSet: '',
                    error: undefined,
                    sent: [
                        expect.objectContaining({
                            to: ['"Test User" <test@example.com>'],
                            html: expect.stringContaining('Click me'),
                            tracked: true,
                        }),
                    ],
                },
            ])('$case', async ({ trackingEnabled, untrackedSet, error, sent }) => {
                invocation.hogFunction.metadata = { tracking_enabled: trackingEnabled }
                const sesService = createService({ sesUntrackedConfigurationSet: untrackedSet })

                const result = await sesService.executeSendEmail(invocation)

                expect(result.error).toEqual(error)
                expect(ses.sent).toEqual(sent)
            })

            it.each([
                {
                    case: 'the workflow and step names',
                    utmParams: undefined,
                    query: 'utm_source=posthog&amp;utm_medium=email&amp;utm_campaign=Spring%20sale&amp;utm_content=Welcome',
                },
                {
                    case: 'rendered custom values',
                    utmParams: { utm_source: 'newsletter', utm_campaign: '{{ "pro" | upcase }}' },
                    query: 'utm_source=newsletter&amp;utm_medium=email&amp;utm_campaign=PRO&amp;utm_content=Welcome',
                },
                {
                    case: 'a rendered value with characters HTML escapes',
                    utmParams: { utm_campaign: '{{ "Starter & Premium" }}' },
                    query: 'utm_source=posthog&amp;utm_medium=email&amp;utm_campaign=Starter%20%26%20Premium&amp;utm_content=Welcome',
                },
                {
                    case: 'the default for a value with a Liquid error',
                    utmParams: { utm_campaign: '{{ person.properties.plan' },
                    query: 'utm_source=posthog&amp;utm_medium=email&amp;utm_campaign=Spring%20sale&amp;utm_content=Welcome',
                },
            ])('tags the links with $case when the step turns UTM tags on', async ({ utmParams, query }) => {
                invocation.hogFunction.metadata = {
                    tracking_enabled: false,
                    utm_tags_enabled: true,
                    utm_params: utmParams,
                    hog_flow_name: 'Spring sale',
                    hog_flow_action_name: 'Welcome',
                }
                invocation.state.actionId = 'action-email'
                const kafka = createRecordingIngestionOutputs([MESSAGE_ASSETS_OUTPUT])
                const messageAssets = new MessageAssetsService(kafka.outputs)
                service['messageAssetsService'] = messageAssets
                const result = await service.executeSendEmail(invocation)
                expect(result.error).toBeUndefined()
                messageAssets.queueInvocationResults([result])
                await messageAssets.flush()
                const [sent] = ses.sent
                const taggedHtml = `<body>Hi! <a href="https://example.com?${query}">Click me</a></body>`
                expect(sent.html).toEqual(taggedHtml)
                // The stored copy behind "View email" shows the links the recipient got.
                expect(kafka.produced(MESSAGE_ASSETS_OUTPUT)).toEqual([expect.objectContaining({ html: taggedHtml })])
            })

            it.each([
                { case: 'an empty list', list: (): string => '', fixedScanner: false },
                { case: 'a list with this team', list: (): string => `${team.id}`, fixedScanner: true },
                { case: 'a list with another team', list: (): string => `${team.id + 1}`, fixedScanner: false },
                { case: 'every team', list: (): string => '*', fixedScanner: true },
            ])('picks the UTM link scanner from $case', async ({ list, fixedScanner }) => {
                service['sesConfig'].utmLinkScannerTeams = list()
                invocation.queueParameters = createEmailParams({
                    from: { integrationId: 1 },
                    html: '<body><a href=https://example.com/pricing>Click me</a></body>',
                })
                invocation.hogFunction.metadata = {
                    tracking_enabled: false,
                    utm_tags_enabled: true,
                    hog_flow_name: 'Spring sale',
                    hog_flow_action_name: 'Welcome',
                }
                const result = await service.executeSendEmail(invocation)
                expect(result.error).toBeUndefined()
                const [sent] = ses.sent
                expect(sent.html).toEqual(
                    fixedScanner
                        ? '<body><a href="https://example.com/pricing?utm_source=posthog&amp;utm_medium=email&amp;utm_campaign=Spring%20sale&amp;utm_content=Welcome">Click me</a></body>'
                        : '<body><a href=https://example.com/pricing>Click me</a></body>'
                )
            })

            const STALE_HREF = 'https://app.posthog-test.com/?ref=email&ph_workflow_run=earlier-run'
            const TAGGED_HREF = 'https://app.posthog-test.com/?ref=email&amp;ph_workflow_run=invocation-1'
            const STRIPPED_HREF = 'https://app.posthog-test.com/?ref=email'
            const CLEAN_HREF = 'https://app.posthog-test.com/pricing'
            const SIGNED_HREF = 'https://app.posthog-test.com/reset?token=reset-token&signature=abc'
            const UNTRACKED_HREF = 'https://app.posthog-test.com/app?ph_workflow_run=earlier-run'

            it.each<{
                case: string
                trackingEnabled: boolean
                allowlisted: boolean
                isTest: boolean
                sensitive: boolean
                clickTrackingEnabled?: boolean
                send?: { sensitive?: boolean; tracking?: { clicks: boolean } }
                teamOptedOut?: boolean
                storedRunLinkTag?: unknown
                href: string
                cleanTagged?: boolean
            }>([
                {
                    case: 'tags the links of a tracked send',
                    trackingEnabled: true,
                    allowlisted: true,
                    isTest: false,
                    sensitive: false,
                    href: TAGGED_HREF,
                },
                {
                    case: 'leaves the links of a team off the allowlist',
                    trackingEnabled: true,
                    allowlisted: false,
                    isTest: false,
                    sensitive: false,
                    href: STALE_HREF,
                },
                {
                    case: 'drops the run ids of earlier sends from the links of a team that turned link tagging off',
                    trackingEnabled: true,
                    allowlisted: true,
                    isTest: false,
                    sensitive: false,
                    teamOptedOut: true,
                    href: STRIPPED_HREF,
                },
                {
                    case: 'drops the run ids of earlier sends from the links of an email that turned link tagging off',
                    trackingEnabled: true,
                    allowlisted: true,
                    isTest: false,
                    sensitive: false,
                    storedRunLinkTag: false,
                    href: STRIPPED_HREF,
                },
                ...['false', 0, null].map((storedRunLinkTag) => ({
                    case: `treats a saved ${JSON.stringify(storedRunLinkTag)} as turning link tagging off`,
                    trackingEnabled: true,
                    allowlisted: true,
                    isTest: false,
                    sensitive: false,
                    storedRunLinkTag,
                    href: STRIPPED_HREF,
                })),
                {
                    case: 'leaves the links of an untracked send',
                    trackingEnabled: false,
                    allowlisted: true,
                    isTest: false,
                    sensitive: false,
                    href: STALE_HREF,
                },
                {
                    case: 'leaves the links of a test send',
                    trackingEnabled: true,
                    allowlisted: true,
                    isTest: true,
                    sensitive: false,
                    href: STALE_HREF,
                },
                {
                    case: 'leaves the links of a sensitive email',
                    trackingEnabled: true,
                    allowlisted: true,
                    isTest: false,
                    sensitive: true,
                    href: STALE_HREF,
                },
                {
                    case: 'tags only the links without a query of a sensitive email that opts in to click tracking',
                    trackingEnabled: true,
                    allowlisted: true,
                    isTest: false,
                    sensitive: true,
                    clickTrackingEnabled: true,
                    href: STALE_HREF,
                    cleanTagged: true,
                },
                {
                    case: 'tags only the links without a query of a sensitive code send that turns clicks on',
                    trackingEnabled: true,
                    allowlisted: true,
                    isTest: false,
                    sensitive: true,
                    send: { tracking: { clicks: true } },
                    href: STALE_HREF,
                    cleanTagged: true,
                },
                {
                    case: "tags only the links without a query of a code send marked sensitive that turns clicks on, on a workflow that isn't sensitive",
                    trackingEnabled: true,
                    allowlisted: true,
                    isTest: false,
                    sensitive: false,
                    send: { sensitive: true, tracking: { clicks: true } },
                    href: STALE_HREF,
                    cleanTagged: true,
                },
                {
                    case: 'leaves the links of a sensitive test send that turns clicks on',
                    trackingEnabled: true,
                    allowlisted: true,
                    isTest: true,
                    sensitive: true,
                    send: { tracking: { clicks: true } },
                    href: STALE_HREF,
                },
                {
                    case: 'leaves the run ids of earlier sends on the links with a query of a sensitive code send that turns clicks on, in a team that turned link tagging off',
                    trackingEnabled: true,
                    allowlisted: true,
                    isTest: false,
                    sensitive: true,
                    send: { tracking: { clicks: true } },
                    teamOptedOut: true,
                    href: STALE_HREF,
                },
                {
                    case: 'leaves the run ids of earlier sends on the links with a query of a sensitive code send that turns clicks on, on an email that turned link tagging off',
                    trackingEnabled: true,
                    allowlisted: true,
                    isTest: false,
                    sensitive: true,
                    send: { tracking: { clicks: true } },
                    storedRunLinkTag: false,
                    href: STALE_HREF,
                },
                {
                    case: 'leaves the links of a template that turns click tracking off',
                    trackingEnabled: true,
                    allowlisted: true,
                    isTest: false,
                    sensitive: false,
                    clickTrackingEnabled: false,
                    href: STALE_HREF,
                },
                {
                    case: "leaves the links of a code send marked sensitive on a workflow that isn't sensitive",
                    trackingEnabled: true,
                    allowlisted: true,
                    isTest: false,
                    sensitive: false,
                    send: { sensitive: true },
                    href: STALE_HREF,
                },
                {
                    case: 'tags the links of a code send marked not sensitive on a sensitive workflow',
                    trackingEnabled: true,
                    allowlisted: true,
                    isTest: false,
                    sensitive: true,
                    send: { sensitive: false },
                    href: TAGGED_HREF,
                },
                {
                    case: 'leaves the links of a code send that opts out of click tracking but keeps opens',
                    trackingEnabled: true,
                    allowlisted: true,
                    isTest: false,
                    sensitive: false,
                    send: { tracking: { clicks: false } },
                    href: STALE_HREF,
                },
            ])(
                '$case with the workflow run id',
                async ({
                    trackingEnabled,
                    allowlisted,
                    isTest,
                    sensitive,
                    clickTrackingEnabled,
                    send,
                    teamOptedOut,
                    storedRunLinkTag,
                    href,
                    cleanTagged,
                }) => {
                    if (teamOptedOut) {
                        await hub.postgres.query(
                            PostgresUse.COMMON_WRITE,
                            `INSERT INTO workflows_teamworkflowsconfig
                                (team_id, capture_workflows_engagement_events, email_tracking_consent_mode,
                                 email_sending_suspension_reason, email_workflow_run_link_tag_enabled)
                             VALUES ($1, false, 'off', '', false)`,
                            [team.id],
                            'test-opt-out-of-workflow-run-link-tag'
                        )
                    }
                    const taggingService = createService({
                        workflowRunLinkTagTeams: allowlisted ? String(team.id) : '',
                    })
                    invocation.hogFunction.metadata = {
                        tracking_enabled: trackingEnabled,
                        sensitive,
                        ...(clickTrackingEnabled !== undefined ? { click_tracking_enabled: clickTrackingEnabled } : {}),
                        ...(storedRunLinkTag !== undefined
                            ? { run_link_tag_enabled: storedRunLinkTag as boolean }
                            : {}),
                    }
                    invocation.state.send = send && {
                        ...send,
                        tracking: { captureEngagement: true, ...send.tracking },
                    }
                    invocation.queueParameters = createEmailParams({
                        from: { integrationId: 1 },
                        html: `<a href="${STALE_HREF}">a</a><a href="${CLEAN_HREF}">b</a><a href="https://example.com/">c</a><a href="${SIGNED_HREF}">d</a><a href="${UNTRACKED_HREF}" data-ph-no-track>e</a>`,
                    })
                    const result = await taggingService.executeSendEmail(invocation, isTest)
                    expect(result.error).toBeUndefined()
                    expect([...ses.sent[0].html!.matchAll(/href="([^"]*)"/g)].map(([, sent]) => sent)).toEqual([
                        href,
                        href === TAGGED_HREF || cleanTagged ? `${CLEAN_HREF}?ph_workflow_run=invocation-1` : CLEAN_HREF,
                        'https://example.com/',
                        SIGNED_HREF,
                        UNTRACKED_HREF,
                    ])
                }
            )

            it('tags a link of a sensitive email that only its UTM tags give a query', async () => {
                const taggingService = createService({
                    workflowRunLinkTagTeams: String(team.id),
                    utmLinkScannerTeams: '*',
                })
                invocation.hogFunction.metadata = {
                    tracking_enabled: true,
                    sensitive: true,
                    utm_tags_enabled: true,
                    hog_flow_name: 'Reset',
                    hog_flow_action_name: 'Email',
                }
                invocation.state.send = { tracking: { captureEngagement: true, clicks: true } }
                invocation.queueParameters = createEmailParams({
                    from: { integrationId: 1 },
                    html: `<a href="${CLEAN_HREF}">b</a>`,
                })
                const result = await taggingService.executeSendEmail(invocation)
                expect(result.error).toBeUndefined()
                expect(ses.sent[0].html).toEqual(
                    `<a href="${CLEAN_HREF}?ph_workflow_run=invocation-1&amp;utm_source=posthog&amp;utm_medium=email&amp;utm_campaign=Reset&amp;utm_content=Email" ses:tags="phl:0">b</a>`
                )
            })

            it('sends without any run id when the link tag lookup fails', async () => {
                const teamConfigDb = await postgresThatDropsConnections(hub.DATABASE_URL, () => true)
                const taggingService = createService(
                    { workflowRunLinkTagTeams: String(team.id) },
                    {},
                    { teamConfigDb: teamConfigDb.postgres }
                )
                // Transactional sends skip the consent read, so the failure reaches the tag lookup.
                invocation.hogFunction.metadata = {
                    tracking_enabled: true,
                    sensitive: false,
                    message_category_type: 'transactional',
                }
                invocation.queueParameters = createEmailParams({
                    from: { integrationId: 1 },
                    html: `<a href="${STALE_HREF}">a</a><a href="${CLEAN_HREF}">b</a>`,
                })

                const result = await taggingService.executeSendEmail(invocation).finally(() => teamConfigDb.close())

                expect(result.error).toBeUndefined()
                expect(ses.sent).toHaveLength(1)
                expect([...ses.sent[0].html!.matchAll(/href="([^"]*)"/g)].map(([, sent]) => sent)).toEqual([
                    STRIPPED_HREF,
                    CLEAN_HREF,
                ])
            })

            it.each([
                ['a double-quoted', `"https://app.posthog-test.com/dl?sig=a>b"`],
                ['a single-quoted', `'https://app.posthog-test.com/dl?sig=a>b'`],
            ])(
                'sends a marked link with %s href holding a > as written, and the next opt-out to SES',
                async (_quoting, href) => {
                    const taggingService = createService({ workflowRunLinkTagTeams: String(team.id) })
                    invocation.hogFunction.metadata = { tracking_enabled: true, sensitive: false }
                    invocation.queueParameters = createEmailParams({
                        from: { integrationId: 1 },
                        html: `<a href=${href} data-ph-no-utm>a</a><a href="https://example.com/" data-ph-no-track>b</a>`,
                    })
                    const result = await taggingService.executeSendEmail(invocation)
                    expect(result.error).toBeUndefined()
                    expect(ses.sent[0].html).toEqual(
                        `<a href=${href} data-ph-no-utm ses:tags="phl:0">a</a><a href="https://example.com/" data-ph-no-track ses:no-track>b</a>`
                    )
                }
            )

            it('records an email_untracked app metric for untracked sends but not for test sends', async () => {
                invocation.state.renderedWorkflowVersion = 3
                const normal = await service.executeSendEmail(invocation)
                expect(normal.metrics.map((m) => m.metric_name)).toEqual(
                    expect.arrayContaining(['email_sent', 'email_untracked'])
                )
                expect(normal.metrics.find((m) => m.metric_name === 'email_untracked')?.app_source_version).toEqual({
                    id: invocation.functionId,
                    version: 3,
                })

                const testSend = await service.executeSendEmail(invocation, true)
                expect(testSend.metrics).toEqual([])
            })

            it('marks the captured send event as untracked so customer-built engagement rates can exclude it', async () => {
                jest.spyOn(
                    (service as any).teamWorkflowsConfigService,
                    'shouldCaptureEngagementEvents'
                ).mockResolvedValue(true)
                const result = await service.executeSendEmail(invocation)
                expect(result.capturedPostHogEvents[0].properties).toMatchObject({
                    $email_tracking_enabled: false,
                })
            })
        })

        describe('recipient tracking consent', () => {
            const trackableHtml = '<body>Hi! <a href="https://example.com">Click me</a></body>'

            const setConsentState = (
                mode: 'off' | 'opt_out' | 'opt_in',
                storedConsent: 'OPTED_IN' | 'OPTED_OUT' | null
            ): void => {
                jest.spyOn(
                    (service as any).teamWorkflowsConfigService,
                    'getEmailTrackingConsentMode'
                ).mockResolvedValue(mode)
                jest.spyOn((service as any).recipientsManager, 'get').mockResolvedValue(
                    storedConsent
                        ? {
                              id: 'pref-1',
                              team_id: team.id,
                              identifier: 'test@example.com',
                              preferences: { $email_tracking: storedConsent },
                              created_at: '',
                              updated_at: '',
                          }
                        : null
                )
            }

            beforeEach(() => {
                invocation.queueParameters = createEmailParams({ from: { integrationId: 1 }, html: trackableHtml })
                invocation.hogFunction.metadata = { message_category_type: 'marketing' }
            })

            it.each([
                ['off mode ignores consent entirely', 'off', null, true],
                ['opt_out mode tracks recipients with no stored preference', 'opt_out', null, true],
                ['opt_out mode does not track recipients who opted out', 'opt_out', 'OPTED_OUT', false],
                ['opt_in mode does not track recipients with no stored preference', 'opt_in', null, false],
                ['opt_in mode tracks recipients who opted in', 'opt_in', 'OPTED_IN', true],
            ] as [string, 'off' | 'opt_out' | 'opt_in', 'OPTED_IN' | 'OPTED_OUT' | null, boolean][])(
                '%s',
                async (_name, mode, storedConsent, expectTracked) => {
                    setConsentState(mode, storedConsent)
                    const result = await service.executeSendEmail(invocation)
                    expect(result.error).toBeUndefined()
                    const sentHtml = ses.sent[0].html
                    if (expectTracked) {
                        // SES sends tag each anchor and let SES report the click, instead of
                        // rewriting the href to a redirect URL.
                        expect(sentHtml).toContain('ses:tags="phl:')
                    } else {
                        expect(sentHtml).toEqual(trackableHtml)
                    }
                }
            )

            it('transactional emails are exempt from consent enforcement', async () => {
                invocation.hogFunction.metadata = { message_category_type: 'transactional' }
                setConsentState('opt_in', null)
                const result = await service.executeSendEmail(invocation)
                expect(result.error).toBeUndefined()
                const sentHtml = ses.sent[0].html
                expect(sentHtml).toContain('ses:tags="phl:')
            })

            it('the step-level toggle wins over consent: tracking_enabled false is untracked even for opted-in recipients', async () => {
                invocation.hogFunction.metadata = { message_category_type: 'marketing', tracking_enabled: false }
                setConsentState('opt_in', 'OPTED_IN')
                const result = await service.executeSendEmail(invocation)
                expect(result.error).toBeUndefined()
                const sentHtml = ses.sent[0].html
                expect(sentHtml).toEqual(trackableHtml)
            })

            it('sends untracked when the consent lookup fails (fail closed)', async () => {
                jest.spyOn(
                    (service as any).teamWorkflowsConfigService,
                    'getEmailTrackingConsentMode'
                ).mockResolvedValue('opt_out')
                jest.spyOn((service as any).recipientsManager, 'get').mockRejectedValue(new Error('db down'))
                const result = await service.executeSendEmail(invocation)
                expect(result.error).toBeUndefined()
                const sentHtml = ses.sent[0].html
                expect(sentHtml).toEqual(trackableHtml)
            })

            it('sends untracked when the consent-mode lookup fails (fail closed)', async () => {
                jest.spyOn(
                    (service as any).teamWorkflowsConfigService,
                    'getEmailTrackingConsentMode'
                ).mockRejectedValue(new Error('db down'))
                const result = await service.executeSendEmail(invocation)
                expect(result.error).toBeUndefined()
                const sentHtml = ses.sent[0].html
                expect(sentHtml).toEqual(trackableHtml)
            })

            it('honors a cc recipient tracking opt-out for the whole send', async () => {
                invocation.queueParameters = createEmailParams({
                    from: { integrationId: 1 },
                    html: trackableHtml,
                    cc: 'cc@example.com',
                })
                jest.spyOn(
                    (service as any).teamWorkflowsConfigService,
                    'getEmailTrackingConsentMode'
                ).mockResolvedValue('opt_out')
                jest.spyOn((service as any).recipientsManager, 'get').mockImplementation(
                    (options: unknown): Promise<any> => {
                        const { identifier } = options as { identifier: string }
                        return Promise.resolve(
                            identifier === 'cc@example.com'
                                ? {
                                      id: 'pref-1',
                                      team_id: team.id,
                                      identifier,
                                      preferences: { $email_tracking: 'OPTED_OUT' },
                                      created_at: '',
                                      updated_at: '',
                                  }
                                : null
                        )
                    }
                )
                const result = await service.executeSendEmail(invocation)
                expect(result.error).toBeUndefined()
                const sentHtml = ses.sent[0].html
                expect(sentHtml).toEqual(trackableHtml)
            })
        })

        it('should report a missing message id', async () => {
            ses.failWith('answer-without-message-id')
            const result = await service.executeSendEmail(invocation)
            expect(result.error).toMatchInlineSnapshot(`"Failed to send email via SES: No messageId returned from SES"`)
            expect(result.emailSendResult).toEqual({ status: 'failed', reason: result.error })
        })

        it.each<
            [string, Record<string, unknown>, string | undefined, number | undefined, boolean, Record<string, string>]
        >([
            ['an ordinary template', {}, 'Test Subject', undefined, false, {}],
            ['a sensitive template', { sensitive: true }, undefined, undefined, false, {}],
            ['a workflow step', {}, 'Test Subject', 3, false, {}],
            ['a workflow email made from a template', { template_uuid: 'template-1' }, 'Test Subject', 3, false, {}],
            ['a transactional email saved without a name', {}, 'Test Subject', undefined, true, {}],
            [
                'a transactional email from a template',
                { template_uuid: 'template-1' },
                'Test Subject',
                undefined,
                true,
                { $email_template_id: 'template-1' },
            ],
            [
                'a code send by key',
                { template_key: 'welcome' },
                'Test Subject',
                undefined,
                true,
                { $email_template_key: 'welcome' },
            ],
            [
                'a transactional step saved with names of the wrong type',
                { template_uuid: 7, template_key: true },
                'Test Subject',
                undefined,
                true,
                {},
            ],
        ])(
            'should capture a $workflows_email_sent PostHog event and version the email_sent metric on success, for %s',
            async (_name, extraMetadata, subject, workflowVersion, transactional, identity) => {
                await captureEngagementEvents()
                invocation.hogFunction.metadata = { ...invocation.hogFunction.metadata, ...extraMetadata }
                invocation.state.renderedWorkflowVersion = workflowVersion
                if (transactional) {
                    invocation.state.globals.event.event = TRANSACTIONAL_EMAIL_EVENT
                }
                const result = await service.executeSendEmail(invocation)
                expect(result.error).toBeUndefined()
                expect(result.capturedPostHogEvents).toHaveLength(1)
                expect(result.capturedPostHogEvents[0]).toMatchObject({
                    team_id: team.id,
                    distinct_id: 'distinct_id',
                    event: '$workflows_email_sent',
                    properties: {
                        $workflow_id: invocation.functionId,
                        $workflow_action_id: invocation.state.actionId,
                        $workflow_invocation_id: 'invocation-1',
                        $email_message_id: ses.sent[0].messageId,
                        $email_to: 'test@example.com',
                        $email_tracking_enabled: true,
                    },
                })
                expect(result.capturedPostHogEvents[0].properties.$email_subject).toEqual(subject)
                expect(result.capturedPostHogEvents[0].properties.$workflow_version).toEqual(workflowVersion)
                expect(result.capturedPostHogEvents[0].properties.$email_transactional).toEqual(
                    transactional ? true : undefined
                )
                expect(
                    result.metrics.find((metric) => metric.metric_name === 'email_sent')?.app_source_version
                ).toEqual(
                    workflowVersion === undefined ? undefined : { id: invocation.functionId, version: workflowVersion }
                )
                expect(
                    Object.fromEntries(
                        Object.entries(result.capturedPostHogEvents[0].properties).filter(([key]) =>
                            key.startsWith('$email_template_')
                        )
                    )
                ).toStrictEqual(identity)
            }
        )

        it('does not capture a PostHog event when engagement capture is disabled for the team', async () => {
            // Default config has capture_workflows_engagement_events=false, so even on success no event is queued.
            const result = await service.executeSendEmail(invocation)
            expect(result.error).toBeUndefined()
            expect(result.capturedPostHogEvents).toHaveLength(0)
        })

        it('should capture a $workflows_email_failed PostHog event on failure', async () => {
            jest.spyOn((service as any).teamWorkflowsConfigService, 'shouldCaptureEngagementEvents').mockResolvedValue(
                true
            )
            ses.failWith({ status: 400, type: 'MessageRejected', message: 'SES error' })
            const result = await service.executeSendEmail(invocation)
            expect(result.error).toBeDefined()
            expect(result.capturedPostHogEvents).toHaveLength(1)
            expect(result.capturedPostHogEvents[0]).toMatchObject({
                event: '$workflows_email_failed',
                distinct_id: 'distinct_id',
            })
        })

        it.each([
            {
                outcome: 'delivered',
                rejectWith: undefined,
                delivered: 1,
                error: undefined,
                metrics: ['email_sent', 'email_untracked'],
            },
            {
                outcome: 'rejected',
                rejectWith: 'SES rejected the email',
                delivered: 0,
                error: expect.stringContaining('SES rejected the email'),
                metrics: ['email_failed'],
            },
        ])(
            'keeps a $outcome send as it was when the engagement setting read fails',
            async ({ rejectWith, delivered, error, metrics }) => {
                const teamConfigDb = await postgresThatDropsConnections(hub.DATABASE_URL, () => true)
                service = createService({}, {}, { teamConfigDb: teamConfigDb.postgres })
                if (rejectWith) {
                    ses.failWith({ status: 400, type: 'MessageRejected', message: rejectWith })
                }
                const failuresBefore = await metricValue('cdp_email_engagement_setting_read_failures_total', {})

                const result = await service.executeSendEmail(invocation)
                await teamConfigDb.close()

                expect(ses.sent).toHaveLength(delivered)
                expect(result.error).toEqual(error)
                expect(result.metrics.map((m) => m.metric_name)).toEqual(metrics)
                expect(result.capturedPostHogEvents).toEqual([])
                expect(result.logs).toContainEqual(
                    expect.objectContaining({
                        level: 'warn',
                        message:
                            'Could not read the engagement setting, so no engagement event was recorded for this email.',
                    })
                )
                expect(await metricValue('cdp_email_engagement_setting_read_failures_total', {})).toBe(
                    failuresBefore + 1
                )
            }
        )
    })
})
