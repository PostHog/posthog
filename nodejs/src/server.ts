import { IntegrationManagerService } from '~/cdp/services/managers/integration-manager.service'
import { PostgresIntegrationSource } from '~/cdp/services/managers/postgres-integration-source'
import { initializePrometheusLabels } from '~/common/api/router'
import { defaultConfig } from '~/common/config/config'
import { createIngestionRedisConnectionConfig, createPosthogRedisConnectionConfig } from '~/common/config/redis-pools'
import { GroupReadRepository } from '~/common/groups/repositories/group-repository.interface'
import { KafkaProducerRegistry } from '~/common/outputs/kafka-producer-registry'
import { createPersonHogClient } from '~/common/personhog'
import { PersonHogGroupReadRepository } from '~/common/personhog/personhog-group-read-repository'
import { PersonHogPersonReadRepository } from '~/common/personhog/personhog-person-read-repository'
import { ConsistentPersonReader, PersonReadRepository } from '~/common/persons/repositories/person-repository'
import { InternalCaptureService } from '~/common/services/internal-capture'
import { InternalFetchService } from '~/common/services/internal-fetch'
import { QuotaLimiting } from '~/common/services/quota-limiting.service'
import { ServerCommands } from '~/common/utils/commands'
import { PostgresRouter } from '~/common/utils/db/postgres'
import { createRedisPoolFromConfig } from '~/common/utils/db/redis'
import { GeoIPService, GeoIPServiceComponent, MmdbMode, resolveCdpMmdbMode } from '~/common/utils/geoip'
import { DEFAULT_LOADER_RETRY } from '~/common/utils/lazy-loader'
import { logger } from '~/common/utils/logger'
import { PubSub } from '~/common/utils/pubsub'
import { TeamManager } from '~/common/utils/team-manager'

import { startEvaluationScheduler } from './ai-observability/evaluation-scheduler/evaluation-scheduler'
import { getPluginServerCapabilities } from './capabilities'
import { CdpApi } from './cdp/cdp-api'
import { CdpConsumerBaseDeps } from './cdp/consumers/cdp-base.consumer'
import { CdpCohortMembershipTriggerConsumer } from './cdp/consumers/cdp-cohort-membership-trigger.consumer'
import { CdpCohortMembershipConsumer } from './cdp/consumers/cdp-cohort-membership.consumer'
import { CdpCyclotronDeadLetterWorker } from './cdp/consumers/cdp-cyclotron-dead-letter-worker.consumer'
import { CdpCyclotronWorkerBatchResolve } from './cdp/consumers/cdp-cyclotron-worker-batch-resolve.consumer'
import {
    CdpCyclotronWorkerClassify,
    createClassifyJobQueue,
    requireClassifyLimiterValkey,
} from './cdp/consumers/cdp-cyclotron-worker-classify.consumer'
import { CdpCyclotronWorkerEmailSandbox } from './cdp/consumers/cdp-cyclotron-worker-email-sandbox.consumer'
import { EMAIL_QUEUE_CONSUMERS } from './cdp/consumers/cdp-cyclotron-worker-email.consumer'
import { CdpCyclotronWorkerHogFlow } from './cdp/consumers/cdp-cyclotron-worker-hogflow.consumer'
import { CdpCyclotronWorker } from './cdp/consumers/cdp-cyclotron-worker.consumer'
import { CdpDatawarehouseEventsConsumer } from './cdp/consumers/cdp-data-warehouse-events.consumer'
import { CdpDlqReplayConsumer } from './cdp/consumers/cdp-dlq-replay.consumer'
import { CdpEventsConsumer } from './cdp/consumers/cdp-events.consumer'
import { CdpHogflowSubscriptionMatcherConsumer } from './cdp/consumers/cdp-hogflow-subscription-matcher.consumer'
import { CdpIntakeConsumer } from './cdp/consumers/cdp-intake.consumer'
import { CdpInternalEventsConsumer } from './cdp/consumers/cdp-internal-event.consumer'
import { CdpLegacyEventsConsumer } from './cdp/consumers/cdp-legacy-event.consumer'
import { CdpPersonUpdatesConsumer } from './cdp/consumers/cdp-person-updates-consumer'
import { CdpRerunWorkerConsumer } from './cdp/consumers/cdp-rerun-worker.consumer'
import { CdpSesWebhooksConsumer } from './cdp/consumers/cdp-ses-webhooks.consumer'
import { createCdpProducerRegistry } from './cdp/outputs/producer-registry'
import { CdpProducerName } from './cdp/outputs/producers'
import { createCdpOutputsRegistry } from './cdp/outputs/registry'
import { CyclotronV2JanitorService, CyclotronV2Manager, CyclotronV2Worker } from './cdp/services/cyclotron-v2'
import { HogFlowScheduleService } from './cdp/services/hogflow-schedule/hogflow-schedule.service'
import { HOGFLOW_BATCH_RESOLVE_QUEUE } from './cdp/services/hogflows/batch-resolver.types'
import { HogFlowBatchPersonQueryService } from './cdp/services/hogflows/hogflow-batch-person-query.service'
import { assertTransactionalApiConfig } from './cdp/services/hogflows/transactional-api-config'
import { CyclotronJobQueueKafka } from './cdp/services/job-queue/job-queue-kafka'
import { CyclotronJobQueuePostgresV2 } from './cdp/services/job-queue/job-queue-postgres-v2'
import {
    CyclotronJobQueueRateLimitedPostgresV2,
    sesRateLimitedQueueOptions,
} from './cdp/services/job-queue/job-queue-rate-limited-postgres-v2'
import { createEmailAttachmentsValkeyPool } from './cdp/services/messaging/attachment-uploads'
import { createFrequencyCapValkeyPool } from './cdp/services/messaging/frequency-cap-valkey-pool'
import { hasEmailSigningKey } from './cdp/services/messaging/helpers/tracking-code'
import { SandboxEmailEvents } from './cdp/services/messaging/sandbox/sandbox-email-events'
import { createSandboxEmailRuntime } from './cdp/services/messaging/sandbox/sandbox-email-runtime'
import { sandboxEmailTestRouter } from './cdp/services/messaging/sandbox/sandbox-email-test-route'
import { sandboxTestSendBucket } from './cdp/services/messaging/sandbox/sandbox-ses-bucket'
import { HogInvocationResultsService } from './cdp/services/monitoring/hog-invocation-results.service'
import { createCrashGuardSettings } from './cdp/services/poison-batch/crash-guard'
import { createSesRateLimiterValkeyPool } from './cdp/services/rate-limiter/rate-limiter-valkey-pool'
import { CYCLOTRON_QUEUE_ROLES, DEAD_LETTER_QUEUE } from './cdp/types'
import { EncryptedFields } from './cdp/utils/encryption-utils'
import { PosthogJwtAudience } from './cdp/utils/jwt-utils'
import { ScopedServiceJwt } from './cdp/utils/scoped-service-jwt'
import { CleanupResources, NodeServer, ServerLifecycle } from './servers/base-server'
import { PluginServerService, PluginsServerConfig, RedisPool } from './types'

/**
 * PluginServer handles CDP, logs, evaluation scheduler, and local-dev combined modes.
 * Ingestion is handled by IngestionGeneralServer, recordings by IngestionSessionRerunServer — see index.ts.
 */
export class PluginServer implements NodeServer {
    readonly lifecycle: ServerLifecycle
    private config: PluginsServerConfig

    // Infrastructure resources (tracked for shutdown cleanup)
    private cdpProducerRegistry?: KafkaProducerRegistry<CdpProducerName>
    private postgres?: PostgresRouter
    private redisPool?: RedisPool
    private posthogRedisPool?: RedisPool
    private pubsub?: PubSub
    private stopGeoIPService?: () => Promise<void>

    constructor(config: Partial<PluginsServerConfig> = {}) {
        this.config = { ...defaultConfig, ...config }
        this.lifecycle = new ServerLifecycle(this.config)
    }

    async start(): Promise<void> {
        return this.lifecycle.start(
            () => this.startServices(),
            () => this.getCleanupResources()
        )
    }

    async stop(error?: Error): Promise<void> {
        return this.lifecycle.stop(() => this.getCleanupResources(), error)
    }

    private async startServices(): Promise<void> {
        initializePrometheusLabels()

        const capabilities = getPluginServerCapabilities(this.config)

        if (capabilities.cdpApiTransactional) {
            assertTransactionalApiConfig(this.config)
        }

        const needsCdp = !!(
            capabilities.cdpProcessedEvents ||
            capabilities.cdpDataWarehouseEvents ||
            capabilities.cdpInternalEvents ||
            capabilities.cdpSesWebhooks ||
            capabilities.cdpIntakeTransactionalEmail ||
            capabilities.cdpIntakeWorkflowWebhook ||
            capabilities.cdpPersonUpdates ||
            capabilities.cdpLegacyOnEvent ||
            capabilities.cdpApi ||
            capabilities.cdpApiTransactional ||
            capabilities.cdpCyclotronWorker ||
            capabilities.cdpCyclotronWorkerHogFlow ||
            capabilities.cdpCyclotronWorkerEmail ||
            capabilities.cdpCyclotronWorkerEmailSandbox ||
            capabilities.cdpCyclotronWorkerClassify ||
            capabilities.cdpCohortMembership ||
            capabilities.cdpCohortMembershipTriggers ||
            capabilities.cdpCyclotronWorkerBatchResolve ||
            capabilities.cdpHogflowSubscriptionMatcher ||
            capabilities.cdpRerunWorker ||
            capabilities.cdpDlqReplay
        )
        // The janitor records poison-pill give-ups as failed invocation results,
        // so it needs the Kafka producer registry — but NOT createCdpSharedServices
        // (persons/geoip/integrations), which the minimal janitor deployment isn't
        // provisioned for (DATABASE_URL=NOT_REQUIRED, personhog off). Gate only the
        // producer on the janitor capability.
        const needsCdpProducer = needsCdp || capabilities.cdpCyclotronV2Janitor
        // 1. Shared infrastructure (always needed)
        const { teamManager } = await this.createSharedInfrastructure()

        // 2. Services shared by CDP (geoip, repos, encryption)
        let cdpServices: Awaited<ReturnType<typeof this.createCdpSharedServices>> | undefined
        if (needsCdpProducer) {
            this.cdpProducerRegistry = await createCdpProducerRegistry(
                this.config.KAFKA_CLIENT_RACK,
                this.config.KAFKA_MSK_CDP_INTAKE_PRODUCER_METADATA_BROKER_LIST
            ).build(this.config)
        }
        if (needsCdp) {
            // Only cdp-api looks up GeoIP: its test invocations run transformations, such as the GeoIP
            // transformation. Destinations get no `geoipLookup`, and no destination plugin reads `meta.geoip`.
            // Some cdp-api deployments have no MMDB, so the deployments that mount one set CDP_MMDB_ENABLED=true.
            const geoipMode = resolveCdpMmdbMode(
                this.config.CDP_MMDB_ENABLED,
                capabilities.cdpApi ? 'optional' : 'disabled'
            )
            cdpServices = await this.createCdpSharedServices({ geoipMode })
        }

        // 3. CDP services (posthog redis, quota limiting)
        let cdpQuotaServices: ReturnType<typeof this.createCdpQuotaServices> | undefined
        if (needsCdp) {
            cdpQuotaServices = this.createCdpQuotaServices(teamManager)
        }

        // Build typed deps objects for consumers. `emailValidationValkey` and `frequencyCapValkey`
        // are null in the shared deps and set only by the cyclotron workers that run the hogflow
        // email action (see `withEmailActionValkeys` at their loaders below) — no
        // other consumer touches the SES or frequency cap Valkey, except cdp-api, which reads
        // the MX-verdict cache to check a transactional email's recipient.
        const cdpDeps: CdpConsumerBaseDeps | undefined = needsCdp
            ? {
                  postgres: this.postgres!,
                  pubSub: this.pubsub!,
                  encryptedFields: cdpServices!.encryptedFields,
                  teamManager,
                  integrationManager: cdpServices!.integrationManager,
                  cdpProducerRegistry: this.cdpProducerRegistry!,
                  internalCaptureService: cdpServices!.internalCaptureService,
                  personRepository: cdpServices!.personRepository,
                  consistentPersonReader: cdpServices!.consistentPersonReader,
                  geoipService: cdpServices!.geoipService,
                  groupRepository: cdpServices!.groupRepository,
                  quotaLimiting: cdpQuotaServices!.quotaLimiting,
                  emailValidationValkey: null,
                  frequencyCapValkey: null,
              }
            : undefined

        const serviceLoaders: (() => Promise<PluginServerService>)[] = []

        if (capabilities.evaluationScheduler) {
            serviceLoaders.push(() =>
                startEvaluationScheduler(this.config, {
                    postgres: this.postgres!,
                    pubSub: this.pubsub!,
                })
            )
        }

        // Create shared job queue backends — each consumer gets the one(s) it needs
        const crashGuardSettings = capabilities.cdpCyclotronWorker ? createCrashGuardSettings(this.config) : null
        const kafkaQueue = new CyclotronJobQueueKafka(
            this.config.KAFKA_CLIENT_RACK,
            this.config,
            this.config.CONSUMER_BATCH_SIZE
        )
        const postgresV2Queue = new CyclotronJobQueuePostgresV2(this.config.CONSUMER_BATCH_SIZE, this.config)

        if (capabilities.cdpProcessedEvents) {
            serviceLoaders.push(async () => {
                const consumer = new CdpEventsConsumer(this.config, cdpDeps!, {
                    hogQueue: kafkaQueue,
                    hogflowQueue: postgresV2Queue,
                })
                await consumer.start()
                return consumer.service
            })
        }

        if (capabilities.cdpDataWarehouseEvents) {
            serviceLoaders.push(async () => {
                const consumer = new CdpDatawarehouseEventsConsumer(this.config, cdpDeps!, {
                    hogQueue: kafkaQueue,
                    hogflowQueue: postgresV2Queue,
                })
                await consumer.start()
                return consumer.service
            })
        }

        if (capabilities.cdpInternalEvents) {
            serviceLoaders.push(async () => {
                const consumer = new CdpInternalEventsConsumer(this.config, cdpDeps!, {
                    hogQueue: kafkaQueue,
                    hogflowQueue: postgresV2Queue,
                })
                await consumer.start()
                return consumer.service
            })
        }

        if (capabilities.cdpPersonUpdates) {
            serviceLoaders.push(async () => {
                const consumer = new CdpPersonUpdatesConsumer(this.config, cdpDeps!, kafkaQueue)
                await consumer.start()
                return consumer.service
            })
        }

        if (capabilities.cdpLegacyOnEvent) {
            serviceLoaders.push(async () => {
                const consumer = new CdpLegacyEventsConsumer(this.config, cdpDeps!)
                await consumer.start()
                return consumer.service
            })
        }

        if (capabilities.cdpApi) {
            serviceLoaders.push(async () => {
                // Batch triggers require the cyclotron-node DB; when it isn't
                // configured (typically local dev), the null producer causes
                // the batch-invocation endpoint to throw on request rather
                // than at boot.
                const batchResolverProducer = this.config.CYCLOTRON_NODE_DATABASE_URL
                    ? new CyclotronV2Manager({
                          pool: { dbUrl: this.config.CYCLOTRON_NODE_DATABASE_URL, maxConnections: 5 },
                          backgroundDepthCheck: this.config.CDP_CYCLOTRON_BACKGROUND_DEPTH_CHECK,
                          rescheduleFloorSeconds: this.config.CYCLOTRON_NODE_RESCHEDULE_FLOOR_SECONDS,
                          rescheduleWakeRatePerSecond: this.config.CYCLOTRON_NODE_RESCHEDULE_WAKE_RATE_PER_SECOND,
                          rescheduleMinWindowSeconds: this.config.CYCLOTRON_NODE_RESCHEDULE_MIN_WINDOW_SECONDS,
                          rescheduleMaxWindowSeconds: this.config.CYCLOTRON_NODE_RESCHEDULE_MAX_WINDOW_SECONDS,
                          rescheduleChunkSize: this.config.CYCLOTRON_NODE_RESCHEDULE_CHUNK_SIZE,
                          rescheduleMaxChunksPerCall: this.config.CYCLOTRON_NODE_RESCHEDULE_MAX_CHUNKS_PER_CALL,
                          rescheduleChunkSleepMs: this.config.CYCLOTRON_NODE_RESCHEDULE_CHUNK_SLEEP_MS,
                          ...CYCLOTRON_QUEUE_ROLES,
                      })
                    : null
                const api = new CdpApi(
                    this.config,
                    {
                        ...cdpDeps!,
                        emailAttachmentsValkey: createEmailAttachmentsValkeyPool(this.config),
                        emailValidationValkey: createSesRateLimiterValkeyPool(this.config, 'email-mx-validation', {
                            optional: true,
                        }),
                    },
                    { hogQueue: kafkaQueue, hogflowQueue: postgresV2Queue },
                    batchResolverProducer
                )
                this.lifecycle.expressApp.use('/', api.router())
                await api.start()
                return api.service
            })
        }

        if (capabilities.cdpApiTransactional) {
            serviceLoaders.push(async () => {
                const transactionalQueue = new CyclotronJobQueuePostgresV2(
                    this.config.CONSUMER_BATCH_SIZE,
                    this.config,
                    {
                        poolName: 'transactional_writer',
                        maxConnections: this.config.CDP_TRANSACTIONAL_CYCLOTRON_MAX_CONNECTIONS,
                        idleTimeoutMs: this.config.CYCLOTRON_NODE_IDLE_TIMEOUT_MS,
                        statementTimeoutMs: this.config.CDP_TRANSACTIONAL_CYCLOTRON_STATEMENT_TIMEOUT_MS,
                        connectionTimeoutMs: this.config.CDP_TRANSACTIONAL_CYCLOTRON_CONNECTION_TIMEOUT_MS,
                    }
                )
                const api = new CdpApi(
                    this.config,
                    {
                        ...cdpDeps!,
                        emailValidationValkey: createSesRateLimiterValkeyPool(this.config, 'email-mx-validation', {
                            optional: true,
                        }),
                    },
                    { hogQueue: kafkaQueue, hogflowQueue: transactionalQueue },
                    null,
                    { mode: 'transactional', isStopping: () => this.lifecycle.stopping }
                )
                this.lifecycle.expressApp.use('/', api.router())
                await api.start()
                return api.service
            })
        }

        if (capabilities.cdpCyclotronWorker) {
            serviceLoaders.push(async () => {
                const deps = { ...cdpDeps!, crashGuardSettings }
                const worker =
                    this.config.CDP_CYCLOTRON_JOB_QUEUE_CONSUMER_KIND === DEAD_LETTER_QUEUE
                        ? new CdpCyclotronDeadLetterWorker(this.config, deps, kafkaQueue)
                        : new CdpCyclotronWorker(this.config, deps, kafkaQueue)
                await worker.start()
                return worker.service
            })
        }

        if (capabilities.cdpCyclotronV2Janitor) {
            if (!this.config.CYCLOTRON_NODE_DATABASE_URL) {
                throw new Error('CYCLOTRON_NODE_DATABASE_URL not configured but required for CyclotronV2JanitorService')
            }
            serviceLoaders.push(async () => {
                // Build a results service so the janitor can record poison-pill
                // give-ups as failed, replayable invocation results before
                // deleting the cyclotron row.
                const outputs = createCdpOutputsRegistry().build(this.cdpProducerRegistry!, this.config)
                const invocationResults = new HogInvocationResultsService(outputs, this.config)
                const janitor = new CyclotronV2JanitorService(
                    {
                        pool: {
                            dbUrl: this.config.CYCLOTRON_NODE_DATABASE_URL!,
                            maxConnections: this.config.CYCLOTRON_NODE_MAX_CONNECTIONS,
                            idleTimeoutMs: this.config.CYCLOTRON_NODE_IDLE_TIMEOUT_MS,
                        },
                        cleanupBatchSize: this.config.CYCLOTRON_NODE_JANITOR_CLEANUP_BATCH_SIZE,
                        cleanupIntervalMs: this.config.CYCLOTRON_NODE_JANITOR_CLEANUP_INTERVAL_MS,
                        stallTimeoutMs: this.config.CYCLOTRON_NODE_JANITOR_STALL_TIMEOUT_MS,
                        maxTouchCount: this.config.CYCLOTRON_NODE_JANITOR_MAX_TOUCH_COUNT,
                        cleanupGraceMs: this.config.CYCLOTRON_NODE_JANITOR_CLEANUP_GRACE_MS,
                        poisonRecoveryEnabled: this.config.CYCLOTRON_NODE_POISON_PILL_RECOVERY_ENABLED,
                        stallBackoffBaseMs: this.config.CYCLOTRON_NODE_JANITOR_STALL_BACKOFF_BASE_MS,
                        stallBackoffMaxMs: this.config.CYCLOTRON_NODE_JANITOR_STALL_BACKOFF_MAX_MS,
                    },
                    invocationResults
                )
                await janitor.start()
                return janitor.service
            })
        }

        if (capabilities.cdpCyclotronWorkerHogFlow) {
            serviceLoaders.push(async () => {
                // Dedicated queue instance per consumer worker — sharing one
                // CyclotronJobQueuePostgresV2 across two consumers (hogflow + email)
                // collides on `this.worker`, `pendingJobs`, and the pg pool. In
                // prod each capability runs in its own pod so they get fresh
                // instances naturally; locally we'd silently double-process when
                // both capabilities are enabled in the same process.
                const queue = new CyclotronJobQueuePostgresV2(this.config.CONSUMER_BATCH_SIZE, this.config)
                const worker = new CdpCyclotronWorkerHogFlow(this.config, this.withEmailActionValkeys(cdpDeps!), queue)
                await worker.start()
                return worker.service
            })
        }

        if (capabilities.cdpSesWebhooks) {
            serviceLoaders.push(async () => {
                const consumer = new CdpSesWebhooksConsumer(this.config, cdpDeps!)
                await consumer.start()
                return consumer.service
            })
        }

        for (const [enabled, kind] of [
            [capabilities.cdpIntakeTransactionalEmail, 'transactional-email'],
            [capabilities.cdpIntakeWorkflowWebhook, 'workflow-webhook'],
        ] as const) {
            if (enabled) {
                serviceLoaders.push(async () => {
                    const consumer = new CdpIntakeConsumer(this.config, cdpDeps!, kind)
                    await consumer.start()
                    return consumer.service
                })
            }
        }

        if (capabilities.cdpRerunWorker) {
            serviceLoaders.push(async () => {
                const worker = new CdpRerunWorkerConsumer(this.config, cdpDeps!, {
                    hog_function: kafkaQueue,
                    hog_flow: postgresV2Queue,
                })
                await worker.start()
                return worker.service
            })
        }

        if (capabilities.cdpDlqReplay) {
            serviceLoaders.push(async () => {
                const worker = new CdpDlqReplayConsumer(this.config, cdpDeps!, {
                    hogQueue: kafkaQueue,
                    hogflowQueue: postgresV2Queue,
                })
                await worker.start()
                return worker.service
            })
        }

        // Boot-time guard: an email-sending deployment must carry a signing key, otherwise every send
        // would either mint an unsigned tracking link or (now that generate() fails closed) fail. Refuse
        // to start instead of degrading silently. The email worker below signs tracking codes.
        const isEmailWorker = capabilities.cdpCyclotronWorkerEmail
        if (isEmailWorker && !hasEmailSigningKey(this.config.ENCRYPTION_SALT_KEYS)) {
            throw new Error(
                'Email worker requires ENCRYPTION_SALT_KEYS to sign tracking codes — refusing to start. ' +
                    'Configure ENCRYPTION_SALT_KEYS so outbound emails never mint unsigned tracking links.'
            )
        }

        if (capabilities.cdpCyclotronWorkerEmail) {
            for (const EmailWorker of Object.values(EMAIL_QUEUE_CONSUMERS)) {
                serviceLoaders.push(async () => {
                    // Dedicated queue instance — see note on cdpCyclotronWorkerHogFlow above.
                    // When the SES rate-limiter Valkey is configured, use the rate-limited
                    // variant so dequeue is gated by a Valkey-backed token bucket. Without
                    // the env var (typical for local dev outside k8s) we fall back to the
                    // plain queue and dequeue is unthrottled.
                    //
                    // Fair dequeue (per-team round-robin) comes from the queue's traits and
                    // applies regardless of whether rate limiting is on.
                    const sesValkey = createSesRateLimiterValkeyPool(this.config)
                    const queue = sesValkey
                        ? new CyclotronJobQueueRateLimitedPostgresV2(
                              this.config.CONSUMER_BATCH_SIZE,
                              this.config,
                              sesRateLimitedQueueOptions(this.config, sesValkey)
                          )
                        : new CyclotronJobQueuePostgresV2(this.config.CONSUMER_BATCH_SIZE, this.config)
                    const worker = new EmailWorker(this.config, this.withEmailActionValkeys(cdpDeps!), queue)
                    await worker.start()
                    return worker.service
                })
            }
        }

        if (capabilities.cdpCyclotronWorkerClassify) {
            serviceLoaders.push(async () => {
                const limiterValkey = requireClassifyLimiterValkey(this.config)
                const worker = new CdpCyclotronWorkerClassify(
                    this.config,
                    { ...cdpDeps!, classifyValkey: limiterValkey },
                    createClassifyJobQueue(this.config, limiterValkey)
                )
                await worker.start()
                return worker.service
            })
        }

        if (capabilities.cdpCyclotronWorkerEmailSandbox) {
            serviceLoaders.push(async () => {
                const sandboxEmail = createSandboxEmailRuntime(this.config, {
                    postgres: this.postgres!,
                    teamManager: cdpDeps!.teamManager,
                    pubSub: cdpDeps!.pubSub,
                })
                const queue = new CyclotronJobQueuePostgresV2(this.config.CONSUMER_BATCH_SIZE, this.config)
                const worker = new CdpCyclotronWorkerEmailSandbox(
                    this.config,
                    {
                        ...cdpDeps!,
                        frequencyCapValkey: createFrequencyCapValkeyPool(this.config, { exitOnRepeatedErrors: false }),
                        sandboxEmail,
                    },
                    queue
                )
                this.lifecycle.expressApp.use(
                    sandboxEmailTestRouter({
                        jwt: new ScopedServiceJwt(
                            PosthogJwtAudience.WORKFLOWS_SANDBOX_EMAIL_TEST,
                            this.config.WORKFLOWS_SANDBOX_EMAIL_TEST_JWT_SECRET
                        ),
                        service: sandboxEmail?.service ?? null,
                        events: sandboxEmail?.events ?? new SandboxEmailEvents(cdpDeps!.teamManager),
                        sesBucket: sandboxTestSendBucket(this.config),
                    })
                )
                await worker.start()
                return worker.service
            })
        }

        if (capabilities.cdpHogflowScheduler) {
            serviceLoaders.push(() => {
                const scheduler = new HogFlowScheduleService(this.config)
                scheduler.start()
                return Promise.resolve(scheduler.service)
            })
        }

        // ServerCommands is always created
        serviceLoaders.push(() => {
            const serverCommands = new ServerCommands(this.pubsub!)
            this.lifecycle.expressApp.use('/', serverCommands.router())
            return Promise.resolve(serverCommands.service)
        })

        if (capabilities.cdpCohortMembership) {
            serviceLoaders.push(async () => {
                const consumer = new CdpCohortMembershipConsumer(this.config, cdpDeps!)
                await consumer.start()
                return consumer.service
            })
        }

        if (capabilities.cdpCohortMembershipTriggers) {
            serviceLoaders.push(async () => {
                const consumer = new CdpCohortMembershipTriggerConsumer(this.config, cdpDeps!, {
                    hogflowQueue: postgresV2Queue,
                })
                await consumer.start()
                return consumer.service
            })
        }

        if (capabilities.cdpHogflowSubscriptionMatcher) {
            serviceLoaders.push(async () => {
                const consumer = new CdpHogflowSubscriptionMatcherConsumer(this.config, cdpDeps!)
                await consumer.start()
                return consumer.service
            })
        }

        if (capabilities.cdpCyclotronWorkerBatchResolve) {
            serviceLoaders.push(async () => {
                if (!this.config.CYCLOTRON_NODE_DATABASE_URL) {
                    throw new Error('CYCLOTRON_NODE_DATABASE_URL is required for CdpCyclotronWorkerBatchResolve')
                }
                const cyclotronWorker = new CyclotronV2Worker({
                    pool: {
                        dbUrl: this.config.CYCLOTRON_NODE_DATABASE_URL,
                        maxConnections: 10,
                    },
                    queueName: HOGFLOW_BATCH_RESOLVE_QUEUE,
                    fairDequeueQueues: CYCLOTRON_QUEUE_ROLES.fairDequeueQueues,
                    pollDelayMs: 100,
                    pollDelayMaxMs: this.config.CDP_CYCLOTRON_BATCH_DELAY_MAX_MS,
                    heartbeatTimeoutMs: this.config.CDP_HOG_FLOW_BATCH_AUDIENCE_FETCH_TIMEOUT_MS + 30_000,
                    // Pages are processed serially, so a bigger dequeue batch adds no throughput —
                    // it only leaves queued peers un-heartbeated behind a slow audience fetch until
                    // the janitor's stall sweep reclaims them. Same shape as the rerun worker.
                    batchMaxSize: 1,
                    boundedPolls: this.config.CDP_CYCLOTRON_BOUNDED_POLLS,
                    releaseWriteRetry: this.config.CDP_CYCLOTRON_RELEASE_WRITE_RETRY,
                    releaseWriteRetryUntilLimitTeams: this.config.CDP_CYCLOTRON_RELEASE_WRITE_RETRY_UNTIL_LIMIT_TEAMS,
                })
                const internalFetchService = new InternalFetchService(
                    this.config.INTERNAL_API_BASE_URL,
                    this.config.INTERNAL_API_SECRET
                )
                const hogFlowBatchPersonQueryService = new HogFlowBatchPersonQueryService(
                    internalFetchService,
                    this.config.CDP_HOG_FLOW_BATCH_AUDIENCE_FETCH_TIMEOUT_MS
                )
                const consumer = new CdpCyclotronWorkerBatchResolve(
                    this.config,
                    cdpDeps!,
                    cyclotronWorker,
                    hogFlowBatchPersonQueryService,
                    internalFetchService
                )
                await consumer.start()
                return consumer.service
            })
        }

        const readyServices = await Promise.all(serviceLoaders.map((loader) => loader()))
        this.lifecycle.services.push(...readyServices)
    }

    /**
     * Grants the SES Valkey pool that backs the shared MX-verdict cache to a worker's
     * deps. Only the cyclotron workers that run the hogflow email action call this, so
     * the pool is never opened on other CDP consumers — an idle Valkey sized for the SES
     * rate limiter shouldn't hold connections from pods that never validate. cdp-api
     * opens the same MX pool itself, for the transactional email recipient check.
     * Null when no SES Valkey host is configured (local dev), in which case
     * EmailValidationService degrades to its local cache + DNS.
     *
     * Also grants the dedicated frequency cap Valkey pool, which the same send path checks.
     */
    private withEmailActionValkeys(deps: CdpConsumerBaseDeps): CdpConsumerBaseDeps {
        return {
            ...deps,
            emailValidationValkey: createSesRateLimiterValkeyPool(this.config, 'email-mx-validation'),
            frequencyCapValkey: createFrequencyCapValkeyPool(this.config),
        }
    }

    private getCleanupResources(): CleanupResources {
        return {
            kafkaProducers: [],
            redisPools: [this.redisPool, this.posthogRedisPool].filter(Boolean) as RedisPool[],
            postgres: this.postgres,
            pubsub: this.pubsub,
            additionalCleanup: async () => {
                await this.stopGeoIPService?.()
                await this.cdpProducerRegistry?.disconnectAll()
            },
        }
    }

    // =========================================================================
    // Service initialization helpers (grouped by domain)
    // =========================================================================

    private async createSharedInfrastructure(): Promise<{ teamManager: TeamManager }> {
        logger.info('ℹ️', 'Connecting to shared infrastructure...')

        this.postgres = new PostgresRouter(this.config, this.config.PLUGIN_SERVER_MODE ?? undefined)
        logger.info('👍', 'Postgres Router ready')

        logger.info('🤔', 'Connecting to ingestion Redis...')
        this.redisPool = createRedisPoolFromConfig({
            connection: createIngestionRedisConnectionConfig(this.config),
            poolMinSize: this.config.REDIS_POOL_MIN_SIZE,
            poolMaxSize: this.config.REDIS_POOL_MAX_SIZE,
        })
        logger.info('👍', 'Ingestion Redis ready')

        this.pubsub = new PubSub(this.redisPool)
        await this.pubsub.start()

        // The CDP consumers fail the batch on a retriable lookup error, so an un-absorbed blip
        // restarts the pod. The hog function and hog flow managers already retry in place.
        const teamManager = new TeamManager(this.postgres, { loaderRetry: DEFAULT_LOADER_RETRY })

        return { teamManager }
    }

    private async createCdpSharedServices({ geoipMode }: { geoipMode: MmdbMode }): Promise<{
        geoipService: GeoIPService
        personRepository: PersonReadRepository
        consistentPersonReader: ConsistentPersonReader | undefined
        groupRepository: GroupReadRepository
        encryptedFields: EncryptedFields
        integrationManager: IntegrationManagerService
        internalCaptureService: InternalCaptureService
    }> {
        const { value: geoipService, stop: stopGeoIPService } = await new GeoIPServiceComponent(
            this.config.MMDB_FILE_LOCATION,
            geoipMode
        ).start()
        this.stopGeoIPService = stopGeoIPService

        const personhogClient = createPersonHogClient(this.config)
        const clientLabel = this.config.PLUGIN_SERVER_MODE ?? 'unknown'

        if (!personhogClient) {
            throw new Error('PersonHog client is required for CDP — set PERSONHOG_ENABLED=true and PERSONHOG_ADDR')
        }

        const personRepository = new PersonHogPersonReadRepository(personhogClient, clientLabel)
        const groupRepository = new PersonHogGroupReadRepository(personhogClient, clientLabel)
        // Its own client name keeps the connection metrics of the two routers apart.
        const leaderLabel = `${clientLabel}-leader`
        const personhogLeaderClient = createPersonHogClient(this.config, {
            addr: this.config.PERSONHOG_LEADER_ADDR,
            clientName: leaderLabel,
        })

        const encryptedFields = new EncryptedFields(this.config.ENCRYPTION_SALT_KEYS)
        const integrationManager = new IntegrationManagerService(
            this.pubsub!,
            new PostgresIntegrationSource(this.postgres!, encryptedFields)
        )
        const internalCaptureService = new InternalCaptureService(this.config)

        return {
            geoipService,
            personRepository,
            consistentPersonReader: personhogLeaderClient
                ? new PersonHogPersonReadRepository(personhogLeaderClient, leaderLabel)
                : undefined,
            groupRepository,
            encryptedFields,
            integrationManager,
            internalCaptureService,
        }
    }

    private createCdpQuotaServices(teamManager: TeamManager): { quotaLimiting: QuotaLimiting } {
        logger.info('🤔', 'Connecting to PostHog Redis...')
        this.posthogRedisPool = createRedisPoolFromConfig({
            connection: createPosthogRedisConnectionConfig(this.config),
            poolMinSize: this.config.REDIS_POOL_MIN_SIZE,
            poolMaxSize: this.config.REDIS_POOL_MAX_SIZE,
        })
        logger.info('👍', 'PostHog Redis ready')

        const quotaLimiting = new QuotaLimiting(this.posthogRedisPool, teamManager)

        return { quotaLimiting }
    }
}
