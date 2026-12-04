import { initializePrometheusLabels } from '~/common/api/router'
import { defaultConfig, overrideConfigWithEnv } from '~/common/config/config'
import {
    createCookielessRedisConnectionConfig,
    createIngestionRedisConnectionConfig,
} from '~/common/config/redis-pools'
import { TophogOutput } from '~/common/outputs'
import { IngestionOutputs } from '~/common/outputs/ingestion-outputs'
import { PersonHogConfig } from '~/common/personhog'
import { UsageIngestionConfig } from '~/common/usage-ingestion'
import { PostgresRouterComponent } from '~/common/utils/db/postgres'
import { RedisPoolComponent } from '~/common/utils/db/redis'
import { DEFAULT_LOADER_RETRY } from '~/common/utils/lazy-loader'
import { logger } from '~/common/utils/logger'
import { PromiseScheduler } from '~/common/utils/promise-scheduler'
import { TeamManagerComponent } from '~/common/utils/team-manager'
import { CookielessManagerComponent } from '~/ingestion/common/cookieless/cookieless-manager'
import { ContainerWithPromiseScheduler } from '~/ingestion/common/ingestion-consumer'
import { KafkaProducerRegistryComponent } from '~/ingestion/common/outputs/producer-registry'
import {
    KafkaDownstreamProducerEnvConfig,
    KafkaUpstreamProducerEnvConfig,
    getDefaultKafkaDownstreamProducerEnvConfig,
    getDefaultKafkaUpstreamProducerEnvConfig,
} from '~/ingestion/common/outputs/producers'
import { Scope, extend, newScope } from '~/ingestion/common/scopes'
import { TopHog, TopHogComponent } from '~/ingestion/framework/tophog'
import { createClientWarningsPipeline, createClientWarningsScope } from '~/ingestion/pipelines/clientwarnings'
import { createHeatmapsPipeline, createHeatmapsScope } from '~/ingestion/pipelines/heatmaps'

import { HogTransformerServiceConfig } from '../cdp/hog-transformations/hog-transformer.service'
import { CommonConfig } from '../common/config'
import { FeedOrderSentinel } from '../ingestion/api/feed-order-sentinel'
import { WorkerIngestServer } from '../ingestion/api/grpc-server'
import {
    DatabaseConnectionConfig,
    IngestionConsumerConfig,
    IngestionOutputsConfig,
    KafkaBrokerConfig,
    KafkaConsumerBaseConfig,
    RedisConnectionsConfig,
    getDefaultIngestionConsumerConfig,
    getDefaultIngestionOutputsConfig,
} from '../ingestion/config'
import {
    HealthCheckResult,
    HealthCheckResultError,
    HealthCheckResultOk,
    PluginServerService,
    RedisPool,
} from '../types'
import { AnalyticsIngestionResources, startAnalyticsIngestion } from './analytics-ingestion'
import { BaseServerConfig, CleanupResources, NodeServer, ServerLifecycle } from './base-server'
import {
    GrpcBatchContext,
    GrpcIngestContext,
    GrpcIngestInput,
    GrpcIngestPipeline,
    GrpcStreamIngestDriver,
} from './grpc-stream-ingest-driver'

interface StartedPipeline {
    pipeline: GrpcIngestPipeline
    promiseScheduler: PromiseScheduler
    stop: () => Promise<void>
}

export type IngestionApiServerConfig = BaseServerConfig &
    IngestionConsumerConfig &
    IngestionOutputsConfig &
    HogTransformerServiceConfig &
    KafkaUpstreamProducerEnvConfig &
    KafkaDownstreamProducerEnvConfig &
    KafkaBrokerConfig &
    DatabaseConnectionConfig &
    RedisConnectionsConfig &
    KafkaConsumerBaseConfig &
    PersonHogConfig &
    UsageIngestionConfig &
    Pick<
        CommonConfig,
        | 'LOG_LEVEL'
        | 'PLUGIN_SERVER_MODE'
        | 'CLOUD_DEPLOYMENT'
        | 'CREDENTIALS_SERVICE_URL'
        | 'CREDENTIALS_SERVICE_INTEGRATIONS_SIGNING_KEY_PATH'
        | 'ENCRYPTION_SALT_KEYS'
        | 'MMDB_FILE_LOCATION'
        | 'CAPTURE_INTERNAL_URL'
        | 'LAZY_LOADER_DEFAULT_BUFFER_MS'
        | 'LAZY_LOADER_MAX_SIZE'
        | 'TASK_TIMEOUT'
        | 'POSTHOG_API_KEY'
        | 'POSTHOG_HOST_URL'
        | 'HEALTHCHECK_MAX_STALE_SECONDS'
        | 'KAFKA_HEALTHCHECK_SECONDS'
    >

export function resolveIngestionApiServerConfig(
    overrides: Partial<IngestionApiServerConfig> = {}
): IngestionApiServerConfig {
    return {
        ...defaultConfig,
        ...overrideConfigWithEnv(getDefaultIngestionConsumerConfig()),
        ...overrideConfigWithEnv(getDefaultKafkaUpstreamProducerEnvConfig()),
        ...overrideConfigWithEnv(getDefaultKafkaDownstreamProducerEnvConfig()),
        ...overrideConfigWithEnv(getDefaultIngestionOutputsConfig()),
        ...overrides,
    }
}

/**
 * Ingestion API server that exposes the ingestion pipeline over the
 * `WorkerIngest` gRPC stream.
 *
 * Paired with the Rust Kafka consumer: the consumer reads from Kafka, routes
 * messages by key, and sends each worker's sub-batches on one ordered stream.
 * The HTTP server only serves health and metrics.
 *
 * Infrastructure setup mirrors IngestionGeneralServer. The difference is that
 * instead of subscribing to Kafka, this server accepts batches over the stream.
 */
export class IngestionApiServer implements NodeServer {
    readonly lifecycle: ServerLifecycle
    private config: IngestionApiServerConfig

    /** Filled as the analytics pipeline opens its infrastructure, so a failed start still closes it. */
    private analyticsResources: AnalyticsIngestionResources = {}

    private grpcServer?: WorkerIngestServer
    private promiseScheduler = new PromiseScheduler()
    // Set in startServices when INGESTION_API_FEED_ORDER_SENTINEL_ENABLED.
    private feedOrderSentinel?: FeedOrderSentinel

    // Latched on the first unexpected pipeline error. The pipeline is a single
    // long-lived instance shared across all streams; a throw can leave it
    // permanently poisoned (e.g. a group exhausted retries), so we mirror the
    // Kafka consumer's contract of crashing and rebuilding rather than serving
    // a wedged pipeline forever.
    private fatalError?: Error
    // Set when a sub-batch is stuck: readiness fails so consumers stop routing
    // here, while liveness passes so the drain is not cut short by a restart.
    private stuckError?: Error

    constructor(config: Partial<IngestionApiServerConfig> = {}) {
        this.config = resolveIngestionApiServerConfig(config)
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
        initializePrometheusLabels(this.config.INGESTION_PIPELINE, this.config.INGESTION_LANE)

        await this.serve(await this.startPipeline())
    }

    private startPipeline(): Promise<StartedPipeline> {
        switch (this.config.INGESTION_PIPELINE) {
            case 'heatmaps':
                return this.startHeatmapsPipeline()
            case 'clientwarnings':
                return this.startClientWarningsPipeline()
            case 'analytics':
            case null:
                return this.startAnalyticsPipeline()
            default:
                throw new Error(`The ingestion API server cannot run pipeline "${this.config.INGESTION_PIPELINE}"`)
        }
    }

    private startHeatmapsPipeline(): Promise<StartedPipeline> {
        const infraScope = extend(this.sharedInfraScope(), 'cookieless-infra', (_container, builder) =>
            builder.add(
                'cookielessRedisPool',
                new RedisPoolComponent({
                    connection: createCookielessRedisConnectionConfig(this.config),
                    poolMinSize: this.config.REDIS_POOL_MIN_SIZE,
                    poolMaxSize: this.config.REDIS_POOL_MAX_SIZE,
                })
            )
        )
        const sharedScope = extend(infraScope, 'shared', (container, builder) =>
            builder
                .add('teamManager', new TeamManagerComponent(container.postgres, { loaderRetry: DEFAULT_LOADER_RETRY }))
                .add('cookielessManager', new CookielessManagerComponent(this.config, container.cookielessRedisPool))
        )
        return this.startScopedPipeline(createHeatmapsScope(this.config, sharedScope), (container) =>
            createHeatmapsPipeline<GrpcIngestInput, GrpcIngestContext, GrpcBatchContext>({
                ...container,
                teamsPrefetchEnabled: this.config.TEAMS_PREFETCH_ENABLED,
                concurrentBatches: this.config.INGESTION_WORKER_CONCURRENT_BATCHES,
            })
        )
    }

    private startClientWarningsPipeline(): Promise<StartedPipeline> {
        const sharedScope = extend(this.sharedInfraScope(), 'shared', (container, builder) =>
            builder.add(
                'teamManager',
                new TeamManagerComponent(container.postgres, { loaderRetry: DEFAULT_LOADER_RETRY })
            )
        )
        return this.startScopedPipeline(createClientWarningsScope(this.config, sharedScope), (container) =>
            createClientWarningsPipeline<GrpcIngestInput, GrpcIngestContext, GrpcBatchContext>({
                ...container,
                teamsPrefetchEnabled: this.config.TEAMS_PREFETCH_ENABLED,
                concurrentBatches: this.config.INGESTION_WORKER_CONCURRENT_BATCHES,
            })
        )
    }

    private sharedInfraScope() {
        return newScope('shared-infra', (builder) =>
            builder
                .add('postgres', new PostgresRouterComponent(this.config, this.config.PLUGIN_SERVER_MODE!))
                .add(
                    'redisPool',
                    new RedisPoolComponent({
                        connection: createIngestionRedisConnectionConfig(this.config),
                        poolMinSize: this.config.REDIS_POOL_MIN_SIZE,
                        poolMaxSize: this.config.REDIS_POOL_MAX_SIZE,
                    })
                )
                .add('producerRegistry', new KafkaProducerRegistryComponent(this.config.KAFKA_CLIENT_RACK, this.config))
        )
    }

    /** The scope owns the infrastructure too, so its stop is the whole teardown. */
    private async startScopedPipeline<
        S extends ContainerWithPromiseScheduler & { outputs: IngestionOutputs<TophogOutput> },
    >(
        scope: Scope<S>,
        createPipeline: (container: S & { topHog: TopHog }) => GrpcIngestPipeline
    ): Promise<StartedPipeline> {
        const scopeWithTopHog = extend(scope, 'tophog', (container, builder) =>
            builder.add(
                'topHog',
                new TopHogComponent({
                    outputs: container.outputs,
                    pipeline: this.config.INGESTION_PIPELINE ?? 'unknown',
                    lane: this.config.INGESTION_LANE ?? 'unknown',
                })
            )
        )
        const { container, stop } = await scopeWithTopHog.start()
        return { pipeline: createPipeline(container), promiseScheduler: container.promiseScheduler, stop }
    }

    private startAnalyticsPipeline(): Promise<StartedPipeline> {
        return startAnalyticsIngestion(this.config, this.promiseScheduler, this.analyticsResources)
    }

    private async serve({ pipeline, promiseScheduler, stop }: StartedPipeline): Promise<void> {
        if (this.config.INGESTION_API_FEED_ORDER_SENTINEL_ENABLED) {
            this.feedOrderSentinel = new FeedOrderSentinel(this.config.INGESTION_API_FEED_ORDER_SENTINEL_MAX_KEYS)
        }
        this.grpcServer = new WorkerIngestServer(
            {
                port: this.config.INGESTION_API_GRPC_PORT,
                maxConcurrentBatches: this.config.INGESTION_WORKER_CONCURRENT_BATCHES,
                maxStreams: this.config.INGESTION_API_GRPC_MAX_STREAMS,
                maxSessions: this.config.INGESTION_API_GRPC_MAX_SESSIONS,
                maxStreamsPerSession: this.config.INGESTION_API_GRPC_MAX_STREAMS_PER_SESSION,
                sessionMemoryMb: this.config.INGESTION_API_GRPC_SESSION_MEMORY_MB,
                sessionIdleTimeoutMs: this.config.INGESTION_API_GRPC_SESSION_IDLE_TIMEOUT_MS,
                readMaxBytes: this.config.INGESTION_API_GRPC_READ_MAX_BYTES,
                drainTimeoutMs: this.config.INGESTION_API_GRPC_DRAIN_TIMEOUT_MS,
                stuckBatchTimeoutMs: this.config.INGESTION_API_GRPC_STUCK_BATCH_TIMEOUT_MS,
                stuckDrainTimeoutMs: this.config.INGESTION_API_GRPC_STUCK_DRAIN_TIMEOUT_MS,
            },
            {
                driver: new GrpcStreamIngestDriver(pipeline, promiseScheduler),
                feedOrderSentinel: this.feedOrderSentinel,
                // A poisoned pipeline is rebuilt by the supervisor, not
                // served: latch unhealthy and shut down once.
                onFatal: (error) => this.crash(error),
                onStuck: (error) => {
                    this.stuckError = error
                },
                onStuckDrained: (error) => this.crash(error),
            }
        )
        await this.grpcServer.start()

        const service: PluginServerService = {
            id: 'ingestion-api',
            onShutdown: async () => {
                try {
                    await this.grpcServer?.stop()
                } finally {
                    await stop()
                }
            },
            healthcheck: () => this.isHealthy(),
            readinessCheck: () => this.isReady(),
        }
        this.lifecycle.services.push(service)
    }

    private isHealthy(): HealthCheckResult {
        // TODO: add output producer health checks
        if (this.fatalError) {
            return new HealthCheckResultError('Ingestion pipeline crashed', { error: this.fatalError.message })
        }
        return new HealthCheckResultOk()
    }

    private crash(error: Error): void {
        if (this.fatalError) {
            return
        }
        this.fatalError = error
        if (this.stuckError) {
            setTimeout(() => {
                logger.error('🧊', 'Stuck-batch shutdown cleanup timed out, exiting')
                process.exit(1)
            }, this.config.INGESTION_API_GRPC_STUCK_CLEANUP_TIMEOUT_MS)
        }
        void this.stop(error)
    }

    private isReady(): HealthCheckResult {
        if (this.stuckError) {
            return new HealthCheckResultError('Sub-batch stuck, draining before exit', {
                error: this.stuckError.message,
            })
        }
        return new HealthCheckResultOk()
    }

    private getCleanupResources(): CleanupResources {
        return {
            kafkaProducers: [],
            redisPools: [
                this.analyticsResources.redisPool,
                this.analyticsResources.cookielessRedisPool,
                this.analyticsResources.featureFlagCalledDedupRedisPool,
            ].filter(Boolean) as RedisPool[],
            postgres: this.analyticsResources.postgres,
            pubsub: this.analyticsResources.pubsub,
            additionalCleanup: async () => {
                this.analyticsResources.cookielessManager?.shutdown()
                // Disconnected last: the store drain in the ingestion-api service's onShutdown produces through them.
                await this.analyticsResources.ingestionProducerRegistry?.disconnectAll()
            },
        }
    }
}
