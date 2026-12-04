import { createIntegrationSource } from '~/cdp/services/managers/create-integration-source'
import { IntegrationManagerService } from '~/cdp/services/managers/integration-manager.service'
import { initializePrometheusLabels } from '~/common/api/router'
import { defaultConfig, overrideConfigWithEnv } from '~/common/config/config'
import {
    CookielessRedisConfig,
    createCookielessRedisConnectionConfig,
    createIngestionRedisConnectionConfig,
} from '~/common/config/redis-pools'
import { HogTransformerComponent } from '~/common/hog-transformations/hog-transformer-component'
import { IngestionOutputsComponent } from '~/common/outputs/ingestion-outputs'
import { PersonHogConfig } from '~/common/personhog'
import { UsageIngestionConfig } from '~/common/usage-ingestion'
import { ServerCommands } from '~/common/utils/commands'
import { PostgresRouter, PostgresRouterComponent } from '~/common/utils/db/postgres'
import { RedisPoolComponent } from '~/common/utils/db/redis'
import { GeoIPServiceComponent, geoipServerDefaultMode } from '~/common/utils/geoip'
import { DEFAULT_LOADER_RETRY } from '~/common/utils/lazy-loader'
import { logger } from '~/common/utils/logger'
import { PubSub } from '~/common/utils/pubsub'
import { TeamManagerComponent } from '~/common/utils/team-manager'
import { CookielessManagerComponent, CookielessManagerConfig } from '~/ingestion/common/cookieless/cookieless-manager'
import { KafkaProducerRegistryComponent } from '~/ingestion/common/outputs/producer-registry'
import {
    KafkaDownstreamProducerEnvConfig,
    KafkaUpstreamProducerEnvConfig,
    getDefaultKafkaDownstreamProducerEnvConfig,
    getDefaultKafkaUpstreamProducerEnvConfig,
} from '~/ingestion/common/outputs/producers'
import { AiConsumerConfig, createAiConsumer } from '~/ingestion/pipelines/ai'
import { createOutputsRegistry as createAiOutputsRegistry } from '~/ingestion/pipelines/ai/outputs/registry'

import {
    HogTransformerServiceConfig,
    HogTransformerServiceDeps,
    createHogTransformerService,
} from '../cdp/hog-transformations/hog-transformer.service'
import { EncryptedFields } from '../cdp/utils/encryption-utils'
import { CommonConfig } from '../common/config'
import { ingestionConsumerService } from '../ingestion/common/ingestion-consumer'
import { extend, newScope } from '../ingestion/common/scopes'
import {
    DatabaseConnectionConfig,
    IngestionOutputsConfig,
    KafkaBrokerConfig,
    KafkaConsumerBaseConfig,
    RedisConnectionsConfig,
    getDefaultIngestionConsumerConfig,
    getDefaultIngestionOutputsConfig,
} from '../ingestion/config'
import { PluginServerService, RedisPool } from '../types'
import { BaseServerConfig, CleanupResources, NodeServer, ServerLifecycle } from './base-server'

/**
 * Complete config type for an ingestion-v2 deployment, which runs the AI pipeline.
 *
 * This is the union of:
 * - BaseServerConfig: HTTP server, profiling, pod termination lifecycle
 * - AiConsumerConfig: the keys the AI consumer reads
 * - CookielessManagerConfig, CookielessRedisConfig: the cookieless manager the server builds for it, and its Redis pool
 * - HogTransformerServiceConfig: the transformation-only keys the in-process hog transformer reads.
 *   No CDP delivery config (Redis, watcher, SES, fetch) - transformations run the synchronous
 *   Hog core alone, so those keys are deliberately absent rather than inherited.
 * - Infrastructure configs: Kafka broker, Postgres, Redis, consumer tuning
 * - Remaining CommonConfig picks: server mode, services, observability
 *
 * This type is the source of truth for which env vars ingestion-v2 deployments need.
 */
export type IngestionGeneralServerConfig = BaseServerConfig &
    AiConsumerConfig &
    CookielessManagerConfig &
    CookielessRedisConfig &
    HogTransformerServiceConfig &
    KafkaBrokerConfig &
    KafkaUpstreamProducerEnvConfig &
    KafkaDownstreamProducerEnvConfig &
    IngestionOutputsConfig &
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
        | 'ENCRYPTION_SALT_KEYS'
        | 'CREDENTIALS_SERVICE_URL'
        | 'CREDENTIALS_SERVICE_INTEGRATIONS_SIGNING_KEY_PATH'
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

export class IngestionGeneralServer implements NodeServer {
    readonly lifecycle: ServerLifecycle
    private config: IngestionGeneralServerConfig

    private postgres?: PostgresRouter
    private redisPool?: RedisPool
    private pubsub?: PubSub
    private stopSharedServices?: () => Promise<void>

    constructor(config: Partial<IngestionGeneralServerConfig> = {}) {
        this.config = {
            ...defaultConfig,
            ...overrideConfigWithEnv(getDefaultIngestionConsumerConfig()),
            ...overrideConfigWithEnv(getDefaultKafkaUpstreamProducerEnvConfig()),
            ...overrideConfigWithEnv(getDefaultKafkaDownstreamProducerEnvConfig()),
            ...overrideConfigWithEnv(getDefaultIngestionOutputsConfig()),
            ...config,
        }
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

        if (this.config.INGESTION_PIPELINE !== 'ai') {
            throw new Error(
                `The ingestion general server cannot run pipeline "${this.config.INGESTION_PIPELINE}", it runs only "ai"`
            )
        }

        // 1. Shared infrastructure — postgres + redis lifetimes are owned
        //    by a server-level Scope so consumers can extend off it via
        //    `Scope.extend` to get them as handles without taking
        //    ownership.
        logger.info('ℹ️', 'Connecting to shared infrastructure...')

        const sharedInfraScope = newScope('shared-infra', (builder) =>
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
                .add(
                    'cookielessRedisPool',
                    new RedisPoolComponent({
                        connection: createCookielessRedisConnectionConfig(this.config),
                        poolMinSize: this.config.REDIS_POOL_MIN_SIZE,
                        poolMaxSize: this.config.REDIS_POOL_MAX_SIZE,
                    })
                )
                .add('producerRegistry', new KafkaProducerRegistryComponent(this.config.KAFKA_CLIENT_RACK, this.config))
        )

        // Services are built off the started infra scope (postgres, redis pools, kafka). They're
        // owned by this scope, so consumers can `Scope.extend` off it to read shared services like
        // the team manager and cookieless manager without taking ownership of their lifecycle.
        const sharedServicesScope = extend(sharedInfraScope, 'shared', (container, builder) =>
            builder
                .add(
                    'teamManager',
                    // Retry transient team-load failures (e.g. a Postgres pooler scale-down returning
                    // ECONNREFUSED). The team loader runs detached in the LazyLoader buffer, so an un-retried
                    // transient failure can surface as an unhandled rejection and restart the worker.
                    new TeamManagerComponent(container.postgres, {
                        loaderRetry: DEFAULT_LOADER_RETRY,
                    })
                )
                .add('cookielessManager', new CookielessManagerComponent(this.config, container.cookielessRedisPool))
                .add(
                    'geoipService',
                    new GeoIPServiceComponent(
                        this.config.MMDB_FILE_LOCATION,
                        geoipServerDefaultMode(this.config.CLOUD_DEPLOYMENT)
                    )
                )
        )

        const sharedServices = await sharedServicesScope.start()
        const postgres = sharedServices.container.postgres
        this.postgres = postgres
        this.redisPool = sharedServices.container.redisPool
        const teamManager = sharedServices.container.teamManager
        const geoipService = sharedServices.container.geoipService
        this.stopSharedServices = sharedServices.stop
        logger.info('👍', 'Postgres Router ready')
        logger.info('👍', 'Ingestion Redis ready')

        const pubsub = new PubSub(this.redisPool)
        this.pubsub = pubsub
        await pubsub.start()

        const encryptedFields = new EncryptedFields(this.config.ENCRYPTION_SALT_KEYS)
        const integrationManager = new IntegrationManagerService(
            pubsub,
            createIntegrationSource({ postgres, encryptedFields, teamManager, config: this.config })
        )

        const serviceLoaders: (() => Promise<PluginServerService>)[] = []

        serviceLoaders.push(async () => {
            // The AI lane can't construct the cdp-owned hog transformer itself (boundary),
            // so the server injects it (and the lane's outputs, which also back the
            // transformer's monitoring) through an AI-specific scope. The consumer owns
            // everything else (incl. its personhog client), taking only config + parent scope.
            const aiOutputs = createAiOutputsRegistry().build(sharedServices.container.producerRegistry, this.config)
            const hogTransformerDeps: HogTransformerServiceDeps = {
                geoipService,
                postgres,
                pubSub: pubsub,
                encryptedFields,
                integrationManager,
                monitoringOutputs: aiOutputs,
                teamManager,
            }
            const aiSharedScope = extend(sharedServicesScope, 'ai-shared', (_container, builder) =>
                builder
                    .add(
                        'hogTransformer',
                        new HogTransformerComponent(() => createHogTransformerService(this.config, hogTransformerDeps))
                    )
                    .add('outputs', new IngestionOutputsComponent(() => aiOutputs))
            )
            const consumerScope = createAiConsumer(this.config, aiSharedScope)
            const { consumer, stop } = await consumerScope.start()
            return ingestionConsumerService(consumer, stop)
        })

        // ServerCommands is always created
        serviceLoaders.push(() => {
            const serverCommands = new ServerCommands(pubsub)
            this.lifecycle.expressApp.use('/', serverCommands.router())
            return Promise.resolve(serverCommands.service)
        })

        const readyServices = await Promise.all(serviceLoaders.map((loader) => loader()))
        this.lifecycle.services.push(...readyServices)
    }

    private getCleanupResources(): CleanupResources {
        return {
            kafkaProducers: [],
            redisPools: [],
            pubsub: this.pubsub,
            additionalCleanup: async () => {
                if (this.stopSharedServices) {
                    await this.stopSharedServices()
                }
            },
        }
    }
}
