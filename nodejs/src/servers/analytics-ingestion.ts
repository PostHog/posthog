import { IntegrationManagerService } from '~/cdp/services/managers/integration-manager.service'
import { PostgresIntegrationSource } from '~/cdp/services/managers/postgres-integration-source'
import {
    createCookielessRedisConnectionConfig,
    createFeatureFlagCalledDedupRedisConnectionConfig,
    createIngestionRedisConnectionConfig,
} from '~/common/config/redis-pools'
import { GroupTypeManager } from '~/common/groups/group-type-manager'
import { ClickhouseGroupRepository } from '~/common/groups/repositories/clickhouse-group-repository'
import { GroupRepository } from '~/common/groups/repositories/group-repository.interface'
import { PostgresGroupRepository } from '~/common/groups/repositories/postgres-group-repository'
import { KafkaProducerRegistry } from '~/common/outputs/kafka-producer-registry'
import { PersonHogConfig, buildGroupRepository, buildPersonRepository, createPersonHogClient } from '~/common/personhog'
import { PersonHogClient } from '~/common/personhog/client'
import { GetOrCreateCoalescer } from '~/common/personhog/get-or-create-coalescer'
import { createIdentityClients } from '~/common/personhog/identity-clients'
import { PersonHogPersonWriteRepository } from '~/common/personhog/personhog-person-write-repository'
import { PostgresPersonRepository } from '~/common/persons/repositories/postgres-person-repository'
import { createEventUsageBatchFactory } from '~/common/usage-ingestion'
import { PostgresRouter } from '~/common/utils/db/postgres'
import { createRedisPoolFromConfig } from '~/common/utils/db/redis'
import { EventIngestionRestrictionManagerComponent } from '~/common/utils/event-ingestion-restrictions'
import { EventSchemaEnforcementManager } from '~/common/utils/event-schema-enforcement-manager'
import { GeoIPServiceComponent, geoipServerDefaultMode } from '~/common/utils/geoip'
import { DEFAULT_LOADER_RETRY } from '~/common/utils/lazy-loader'
import { logger } from '~/common/utils/logger'
import { PromiseScheduler } from '~/common/utils/promise-scheduler'
import { PubSub } from '~/common/utils/pubsub'
import { TeamManager } from '~/common/utils/team-manager'
import { CookielessManager } from '~/ingestion/common/cookieless/cookieless-manager'
import { BatchWritingGroupStore } from '~/ingestion/common/groups/batch-writing-group-store'
import { buildIngestionProducerRegistry } from '~/ingestion/common/outputs/producer-registry'
import { ProducerName } from '~/ingestion/common/outputs/producers'
import { BatchWritingPersonsStore } from '~/ingestion/common/persons/batch-writing-person-store'
import { effectivePersonMergeEventsEnabled } from '~/ingestion/common/persons/person-merge-event'
import { PersonhogPersonsStore } from '~/ingestion/common/persons/personhog-persons-store'
import { PersonsStore } from '~/ingestion/common/persons/persons-store'
import {
    RoutingPersonsStore,
    assertPersonsStoreModeConfig,
    parsePersonsStoreMode,
} from '~/ingestion/common/persons/routing-persons-store'
import {
    FlushBatchStoresOutputs,
    createGroupProducePromises,
    createPersonProducePromises,
} from '~/ingestion/common/steps/event-processing/flush-batch-stores-step'
import { TopHog } from '~/ingestion/framework/tophog'
import {
    JoinedIngestionPipelineConfig,
    JoinedIngestionPipelineContext,
    JoinedIngestionPipelineDeps,
    JoinedIngestionPipelineInput,
    createJoinedIngestionPipeline,
} from '~/ingestion/pipelines/analytics/joined-ingestion-pipeline'
import { createOutputsRegistry } from '~/ingestion/pipelines/analytics/outputs/registry'

import {
    HogTransformerServiceDeps,
    createHogTransformerService,
} from '../cdp/hog-transformations/hog-transformer.service'
import { EncryptedFields } from '../cdp/utils/encryption-utils'
import { EventFilterManagerComponent } from '../ingestion/common/event-filters'
import { createFeatureFlagCalledDedupService } from '../ingestion/common/feature-flag-called-dedup/feature-flag-called-dedup-service'
import { createFlagEvaluationsService } from '../ingestion/common/flag-evaluations/flag-evaluations-service'
import { MainLaneOverflowRedirect } from '../ingestion/common/overflow-redirect/main-lane-overflow-redirect'
import { OverflowLaneOverflowRedirect } from '../ingestion/common/overflow-redirect/overflow-lane-overflow-redirect'
import { OverflowRedirectService } from '../ingestion/common/overflow-redirect/overflow-redirect-service'
import { RedisOverflowRepository } from '../ingestion/common/overflow-redirect/overflow-redis-repository'
import { createAnalyticsOverflowStrategies } from '../ingestion/common/overflow-redirect/overflow-strategy'
import { RedisPool } from '../types'
import { GrpcBatchContext, GrpcIngestPipeline } from './grpc-stream-ingest-driver'
import type { IngestionApiServerConfig } from './ingestion-api-server'

/** Infrastructure the analytics pipeline opens. The caller closes it after `stop`, and after a start that failed. */
export interface AnalyticsIngestionResources {
    postgres?: PostgresRouter
    ingestionProducerRegistry?: KafkaProducerRegistry<ProducerName>
    redisPool?: RedisPool
    cookielessRedisPool?: RedisPool
    featureFlagCalledDedupRedisPool?: RedisPool
    cookielessManager?: CookielessManager
    pubsub?: PubSub
}

export interface StartedAnalyticsIngestion {
    pipeline: GrpcIngestPipeline
    promiseScheduler: PromiseScheduler
    /** The repository the pipeline reads and writes groups through. */
    groupRepository: GroupRepository
    /** Drains the stores and stops the pipeline's services. `resources` stay open for the drain to produce through. */
    stop: () => Promise<void>
}

export interface AnalyticsStores {
    personsStore?: BatchWritingPersonsStore
    /**
     * The store the pipeline was handed. Shutdown goes through this so the
     * routing store's own lifecycle rules run: in shadow, a personhog
     * fault must not fail process cleanup.
     */
    pipelinePersonsStore?: PersonsStore
    personhogClientClosers: Array<() => void>
    groupStore?: BatchWritingGroupStore
    // Held so the shutdown drain can produce the ClickHouse messages a store flush returns.
    ingestionOutputs?: FlushBatchStoresOutputs
}

export async function startAnalyticsIngestion(
    config: IngestionApiServerConfig,
    promiseScheduler: PromiseScheduler,
    resources: AnalyticsIngestionResources
): Promise<StartedAnalyticsIngestion> {
    const stores: AnalyticsStores = { personhogClientClosers: [] }
    // 1. Shared infrastructure
    logger.info('ℹ️', 'Connecting to shared infrastructure...')

    resources.postgres = new PostgresRouter(config, config.PLUGIN_SERVER_MODE!)
    logger.info('👍', 'Postgres Router ready')

    logger.info('🤔', 'Connecting to ingestion Redis...')
    resources.redisPool = createRedisPoolFromConfig({
        connection: createIngestionRedisConnectionConfig(config),
        poolMinSize: config.REDIS_POOL_MIN_SIZE,
        poolMaxSize: config.REDIS_POOL_MAX_SIZE,
    })
    logger.info('👍', 'Ingestion Redis ready')

    resources.pubsub = new PubSub(resources.redisPool)
    await resources.pubsub.start()

    const teamManager = new TeamManager(resources.postgres, { loaderRetry: DEFAULT_LOADER_RETRY })

    // 2. Ingestion + CDP shared services (geoip, repos, encryption)
    const { value: geoipService, stop: stopGeoIPService } = await new GeoIPServiceComponent(
        config.MMDB_FILE_LOCATION,
        geoipServerDefaultMode(config.CLOUD_DEPLOYMENT)
    ).start()

    const personhogClient = createPersonHogClient(config)
    const clientLabel = config.PLUGIN_SERVER_MODE ?? 'unknown'

    const postgresPersonRepository = new PostgresPersonRepository(resources.postgres, {
        calculatePropertiesSize: config.PERSON_UPDATE_CALCULATE_PROPERTIES_SIZE,
        personBatchWritePerKeyTeamAllowlist: config.PERSON_BATCH_WRITING_PER_KEY_TEAM_ALLOWLIST,
    })
    const personRepository = buildPersonRepository(
        personhogClient,
        postgresPersonRepository,
        config.PERSONHOG_PERSONS_ROLLOUT_PERCENTAGE,
        config.PERSONHOG_PERSONS_ROLLOUT_TEAM_IDS,
        clientLabel
    )
    const postgresGroupRepository = new PostgresGroupRepository(resources.postgres)

    const groupRepository = buildGroupRepository(
        personhogClient,
        postgresGroupRepository,
        config.PERSONHOG_GROUPS_ROLLOUT_PERCENTAGE,
        config.PERSONHOG_GROUPS_ROLLOUT_TEAM_IDS,
        clientLabel
    )

    const encryptedFields = new EncryptedFields(config.ENCRYPTION_SALT_KEYS)
    const integrationManager = new IntegrationManagerService(
        resources.pubsub,
        new PostgresIntegrationSource(resources.postgres, encryptedFields)
    )

    // 3. Ingestion-specific services
    logger.info('🤔', 'Connecting to cookieless Redis...')
    resources.cookielessRedisPool = createRedisPoolFromConfig({
        connection: createCookielessRedisConnectionConfig(config),
        poolMinSize: config.REDIS_POOL_MIN_SIZE,
        poolMaxSize: config.REDIS_POOL_MAX_SIZE,
    })
    logger.info('👍', 'Cookieless Redis ready')

    resources.cookielessManager = new CookielessManager(config, resources.cookielessRedisPool)

    // Dedicated $feature_flag_called dedup Redis; falls back to ingestion until the host is set.
    resources.featureFlagCalledDedupRedisPool = createRedisPoolFromConfig({
        connection: createFeatureFlagCalledDedupRedisConnectionConfig(config),
        poolMinSize: config.REDIS_POOL_MIN_SIZE,
        poolMaxSize: config.REDIS_POOL_MAX_SIZE,
    })

    const groupTypeManager = new GroupTypeManager(groupRepository, teamManager, {
        loaderRetry: DEFAULT_LOADER_RETRY,
    })

    // 4. Kafka producers for pipeline outputs (not consuming from Kafka)
    resources.ingestionProducerRegistry = await buildIngestionProducerRegistry(config.KAFKA_CLIENT_RACK, config)
    const ingestionOutputs = createOutputsRegistry().build(resources.ingestionProducerRegistry, config)
    stores.ingestionOutputs = ingestionOutputs
    const clickhouseGroupRepository = new ClickhouseGroupRepository(ingestionOutputs)

    const topicFailures = await ingestionOutputs.checkTopics()
    if (topicFailures.length > 0) {
        throw new Error(`Output topic verification failed for: ${topicFailures.join(', ')}`)
    }

    // 5. HogTransformer
    const hogTransformerDeps: HogTransformerServiceDeps = {
        geoipService,
        postgres: resources.postgres,
        pubSub: resources.pubsub,
        encryptedFields,
        integrationManager,
        monitoringOutputs: ingestionOutputs,
        teamManager,
    }
    const hogTransformer = createHogTransformerService(config, hogTransformerDeps)
    await hogTransformer.start()

    // 6. Pipeline dependencies
    const overflowRedisRepository = new RedisOverflowRepository({
        redisPool: resources.redisPool,
        redisTTLSeconds: config.INGESTION_STATEFUL_OVERFLOW_REDIS_TTL_SECONDS,
    })

    let overflowRedirectService: OverflowRedirectService | undefined
    if (config.INGESTION_OVERFLOW_MODE === 'redirect') {
        overflowRedirectService = new MainLaneOverflowRedirect({
            redisRepository: overflowRedisRepository,
            localCacheTTLSeconds: config.INGESTION_STATEFUL_OVERFLOW_LOCAL_CACHE_TTL_SECONDS,
            localCacheMaxSize: config.INGESTION_STATEFUL_OVERFLOW_LOCAL_CACHE_MAX_SIZE,
            strategies: createAnalyticsOverflowStrategies({
                eventBucketCapacity: config.EVENT_OVERFLOW_BUCKET_CAPACITY,
                eventReplenishRate: config.EVENT_OVERFLOW_BUCKET_REPLENISH_RATE,
                mergeEventBucketCapacity: config.MERGE_EVENT_OVERFLOW_BUCKET_CAPACITY,
                mergeEventReplenishRate: config.MERGE_EVENT_OVERFLOW_BUCKET_REPLENISH_RATE,
            }),
            overflowType: 'events',
        })
    }

    let overflowLaneTTLRefreshService: OverflowRedirectService | undefined
    if (config.INGESTION_OVERFLOW_MODE === 'consume') {
        overflowLaneTTLRefreshService = new OverflowLaneOverflowRedirect({
            redisRepository: overflowRedisRepository,
            overflowType: 'events',
        })
    }

    const { value: eventIngestionRestrictionManager, stop: stopEventIngestionRestrictionManager } =
        await new EventIngestionRestrictionManagerComponent(resources.redisPool, {
            pipeline: 'analytics',
            staticDropEventTokens: config.DROP_EVENTS_BY_TOKEN_DISTINCT_ID.split(',').filter(Boolean),
            staticSkipPersonTokens: config.SKIP_PERSONS_PROCESSING_BY_TOKEN_DISTINCT_ID.split(',').filter(Boolean),
            staticForceOverflowTokens: config.INGESTION_FORCE_OVERFLOW_BY_TOKEN_DISTINCT_ID.split(',').filter(Boolean),
        }).start()

    stores.personsStore = new BatchWritingPersonsStore(personRepository, ingestionOutputs, {
        dbWriteMode: config.PERSON_BATCH_WRITING_DB_WRITE_MODE,
        useBatchUpdates: config.PERSON_BATCH_WRITING_USE_BATCH_UPDATES,
        maxConcurrentUpdates: config.PERSON_BATCH_WRITING_MAX_CONCURRENT_UPDATES,
        maxOptimisticUpdateRetries: config.PERSON_BATCH_WRITING_MAX_OPTIMISTIC_UPDATE_RETRIES,
        optimisticUpdateRetryInterval: config.PERSON_BATCH_WRITING_OPTIMISTIC_UPDATE_RETRY_INTERVAL_MS,
        updateAllProperties: config.PERSON_PROPERTIES_UPDATE_ALL,
        mergeLockedOutcomeTeamAllowlist: config.PERSON_MERGE_LOCKED_OUTCOME_TEAM_ALLOWLIST,
        mergeEventsEnabled: effectivePersonMergeEventsEnabled(config),
        mergeEventsPartitionCount: config.PERSON_MERGE_EVENTS_PARTITION_COUNT,
        mergeEventsTeamAllowlist: config.PERSON_MERGE_EVENTS_TEAM_ALLOWLIST,
        mergeNoopMappingEmissionEnabled: config.PERSON_MERGE_NOOP_MAPPING_EMISSION_ENABLED,
        mergeNoopMappingEmissionCacheSize: config.PERSON_MERGE_NOOP_MAPPING_EMISSION_CACHE_SIZE,
        mergeNoopMappingEmissionTtlMs: config.PERSON_MERGE_NOOP_MAPPING_EMISSION_TTL_MS,
    })
    // Which backend person writes land in, deployment-wide: pg (the
    // default) builds nothing new; the other modes construct the
    // personhog store, shadow keeping pg authoritative.
    const personsStoreMode = parsePersonsStoreMode(config.PERSONS_STORE_MODE)
    assertPersonsStoreModeConfig(personsStoreMode, {
        routerAddr: config.PERSONHOG_ADDR,
        identityAddr: config.PERSONHOG_IDENTITY_ADDR,
    })
    let personsStore: PersonsStore = stores.personsStore
    if (personsStoreMode !== 'pg') {
        const personhog = createPersonhogPersonsStore(config)
        stores.personhogClientClosers = personhog.closers
        personsStore = new RoutingPersonsStore(stores.personsStore, personhog.store, personsStoreMode)
    }
    stores.pipelinePersonsStore = personsStore

    stores.groupStore = new BatchWritingGroupStore(groupRepository, clickhouseGroupRepository, {
        useBatchUpdates: config.GROUP_BATCH_WRITING_USE_BATCH_UPDATES,
        useBatchCreates: config.GROUP_BATCH_WRITING_USE_BATCH_CREATES,
        maxConcurrentUpdates: config.GROUP_BATCH_WRITING_MAX_CONCURRENT_UPDATES,
        maxOptimisticUpdateRetries: config.GROUP_BATCH_WRITING_MAX_OPTIMISTIC_UPDATE_RETRIES,
        optimisticUpdateRetryInterval: config.GROUP_BATCH_WRITING_OPTIMISTIC_UPDATE_RETRY_INTERVAL_MS,
    })
    const groupStore = stores.groupStore

    const topHog = new TopHog({
        outputs: ingestionOutputs,
        pipeline: config.INGESTION_PIPELINE ?? 'unknown',
        lane: config.INGESTION_LANE ?? 'unknown',
    })
    topHog.start()

    // 7. Create the ingestion pipeline
    const joinedPipelineConfig: JoinedIngestionPipelineConfig = {
        eventSchemaEnforcementEnabled: config.EVENT_SCHEMA_ENFORCEMENT_ENABLED,
        overflowMode: config.INGESTION_OVERFLOW_MODE,
        preservePartitionLocality: config.INGESTION_OVERFLOW_PRESERVE_PARTITION_LOCALITY,
        personsPrefetchEnabled: config.PERSONS_PREFETCH_ENABLED,
        groupsPrefetchEnabled: config.GROUPS_PREFETCH_ENABLED,
        teamsPrefetchEnabled: config.TEAMS_PREFETCH_ENABLED,
        eventSchemasPrefetchEnabled: config.EVENT_SCHEMAS_PREFETCH_ENABLED,
        hogFunctionsPrefetchEnabled: config.HOG_FUNCTIONS_PREFETCH_ENABLED,
        outputs: ingestionOutputs,
        perDistinctIdOptions: {
            SKIP_UPDATE_EVENT_AND_PROPERTIES_STEP: config.SKIP_UPDATE_EVENT_AND_PROPERTIES_STEP,
            PERSON_MERGE_MOVE_DISTINCT_ID_LIMIT: config.PERSON_MERGE_MOVE_DISTINCT_ID_LIMIT,
            PERSON_MERGE_ASYNC_ENABLED: config.PERSON_MERGE_ASYNC_ENABLED,
            PERSON_MERGE_SYNC_BATCH_SIZE: config.PERSON_MERGE_SYNC_BATCH_SIZE,
            PERSON_MERGE_FOLD_ENABLED: config.PERSON_MERGE_FOLD_ENABLED,
            PERSON_MERGE_FOLD_TEAM_ALLOWLIST: config.PERSON_MERGE_FOLD_TEAM_ALLOWLIST,
            PERSONHOG_IDENTITY_EMITS_MERGE_WARNINGS: config.PERSONHOG_IDENTITY_EMITS_MERGE_WARNINGS,
            PERSON_MERGE_NOT_APPLIED_WAIT_MS: config.PERSON_MERGE_NOT_APPLIED_WAIT_MS,
            PERSON_JSONB_SIZE_ESTIMATE_ENABLE: config.PERSON_JSONB_SIZE_ESTIMATE_ENABLE,
            PERSON_PROPERTIES_UPDATE_ALL: config.PERSON_PROPERTIES_UPDATE_ALL,
            FLAG_CALLED_PERSONLESS_DEFAULT_TEAMS: config.FLAG_CALLED_PERSONLESS_DEFAULT_TEAMS,
            FLAG_CALLED_PERSONLESS_EXCLUDED_TEAMS: config.FLAG_CALLED_PERSONLESS_EXCLUDED_TEAMS,
            EXPERIMENT_EXPOSURE_DUPLICATION_TEAMS: config.EXPERIMENT_EXPOSURE_DUPLICATION_TEAMS,
        },
        concurrentBatches: config.INGESTION_WORKER_CONCURRENT_BATCHES,
        createEventUsageBatch: createEventUsageBatchFactory(config, 'events'),
    }
    const eventFilterManagerStarted = await new EventFilterManagerComponent(resources.postgres, {
        pipeline: 'analytics',
    }).start()
    const featureFlagCalledDedupService = createFeatureFlagCalledDedupService(
        resources.featureFlagCalledDedupRedisPool,
        config
    )
    const flagEvaluationsService = createFlagEvaluationsService(config)

    const joinedPipelineDeps: JoinedIngestionPipelineDeps = {
        personsStore,
        groupStore,
        hogTransformer: hogTransformer,
        eventFilterManager: eventFilterManagerStarted.value,
        eventIngestionRestrictionManager,
        // Schema loads run detached in the LazyLoader buffer, so an un-retried transient
        // failure can surface as an unhandled rejection and restart the worker.
        eventSchemaEnforcementManager: new EventSchemaEnforcementManager(resources.postgres, {
            loaderRetry: DEFAULT_LOADER_RETRY,
        }),
        promiseScheduler: promiseScheduler,
        overflowRedirectService,
        overflowLaneTTLRefreshService,
        featureFlagCalledDedupService,
        flagEvaluationsService,
        teamManager,
        cookielessManager: resources.cookielessManager,
        groupTypeManager,
        topHog: topHog,
    }
    const pipeline = createJoinedIngestionPipeline<
        JoinedIngestionPipelineInput,
        JoinedIngestionPipelineContext,
        GrpcBatchContext
    >(joinedPipelineConfig, joinedPipelineDeps)
    return {
        pipeline,
        promiseScheduler: promiseScheduler,
        groupRepository,
        // Runs before the lifecycle ends Postgres and Redis, so the store drain finishes here.
        stop: async () => {
            try {
                await drainStores(stores)
            } finally {
                await topHog.stop()
                await hogTransformer.stop()
                await eventFilterManagerStarted.stop()
                await stopEventIngestionRestrictionManager()
                await stopGeoIPService()
            }
        },
    }
}

/** The persons store that writes through PersonHog, and the functions that close its clients. */
export function createPersonhogPersonsStore(
    config: Pick<
        IngestionApiServerConfig,
        | keyof PersonHogConfig
        | 'PERSONHOG_STORE_MAX_CONCURRENT_UPDATES'
        | 'PERSONHOG_STORE_FLUSH_TRANSIENT_RETRY_BUDGET_MS'
        | 'PERSONHOG_SYNC_MERGE_MOVE_LIMIT'
        | 'PERSONHOG_SETTLE_SAME_PERSON_MERGES_TEAM_ALLOWLIST'
        | 'PERSON_PROPERTIES_UPDATE_ALL'
    >
): { store: PersonhogPersonsStore; closers: Array<() => void> } {
    const routerClient = PersonHogClient.fromConfig({
        addr: config.PERSONHOG_ADDR,
        useTls: config.PERSONHOG_TLS,
        timeoutMs: config.PERSONHOG_TIMEOUT_MS,
        readMaxBytes: config.PERSONHOG_READ_MAX_BYTES,
        writeMaxBytes: config.PERSONHOG_WRITE_MAX_BYTES,
        clientName: 'ingestion-persons-store',
        initialStreamWindowBytes: config.PERSONHOG_INITIAL_STREAM_WINDOW_BYTES,
        initialConnectionWindowBytes: config.PERSONHOG_INITIAL_CONNECTION_WINDOW_BYTES,
    })
    const identityClients = createIdentityClients(
        {
            addr: config.PERSONHOG_IDENTITY_ADDR,
            useTls: config.PERSONHOG_TLS,
            timeoutMs: config.PERSONHOG_IDENTITY_TIMEOUT_MS,
            clientName: 'ingestion-persons-store',
            initialStreamWindowBytes: config.PERSONHOG_INITIAL_STREAM_WINDOW_BYTES,
            initialConnectionWindowBytes: config.PERSONHOG_INITIAL_CONNECTION_WINDOW_BYTES,
        },
        { mergeTimeoutMs: config.PERSONHOG_MERGE_TIMEOUT_MS }
    )
    const createCoalescer = config.PERSONHOG_BATCH_CREATE_ENABLED
        ? new GetOrCreateCoalescer(identityClients.identity, {
              windowMs: config.PERSONHOG_BATCH_CREATE_WINDOW_MS,
              maxBatchSize: config.PERSONHOG_BATCH_CREATE_MAX_SIZE,
              maxBatchBytes: config.PERSONHOG_BATCH_CREATE_MAX_BYTES,
              clientLabel: 'ingestion-persons-store',
          })
        : undefined
    const writeRepository = new PersonHogPersonWriteRepository(
        routerClient,
        identityClients.identity,
        'ingestion-persons-store',
        createCoalescer
    )
    const store = new PersonhogPersonsStore(writeRepository, {
        maxConcurrentUpdates: config.PERSONHOG_STORE_MAX_CONCURRENT_UPDATES,
        flushTransientRetryBudgetMs: config.PERSONHOG_STORE_FLUSH_TRANSIENT_RETRY_BUDGET_MS,
        updateAllProperties: config.PERSON_PROPERTIES_UPDATE_ALL,
        syncMergeMoveLimit: config.PERSONHOG_SYNC_MERGE_MOVE_LIMIT,
        requestTimeoutMs: config.PERSONHOG_TIMEOUT_MS,
        mergeTimeoutMs: config.PERSONHOG_MERGE_TIMEOUT_MS,
        settleSamePersonMergesTeamAllowlist: config.PERSONHOG_SETTLE_SAME_PERSON_MERGES_TEAM_ALLOWLIST,
    })
    return { store, closers: [() => routerClient.close(), identityClients.close] }
}

/** Drains both stores even when one fails, then rethrows the first failure. */
export async function drainStores(stores: AnalyticsStores): Promise<void> {
    const results = await Promise.allSettled([drainPersonsStore(stores), drainGroupStore(stores)])
    stores.personhogClientClosers.forEach((close) => close())
    const failed = results.find((result): result is PromiseRejectedResult => result.status === 'rejected')
    if (failed) {
        throw failed.reason
    }
}

async function drainPersonsStore(stores: AnalyticsStores): Promise<void> {
    // In shadow mode the pipeline's store is the routing store, so both backends write the pending updates.
    const personsStore = stores.pipelinePersonsStore ?? stores.personsStore
    if (!personsStore) {
        return
    }
    const flushResults = await personsStore.flush()
    if (stores.ingestionOutputs) {
        await Promise.all(createPersonProducePromises(flushResults, stores.ingestionOutputs))
    }
    await personsStore.shutdown()
}

async function drainGroupStore(stores: AnalyticsStores): Promise<void> {
    if (!stores.groupStore) {
        return
    }
    const flushResults = await stores.groupStore.flush()
    // flush() leaves the ClickHouse messages to the caller; skipping them would write Postgres only.
    if (flushResults.length > 0 && stores.ingestionOutputs) {
        await Promise.all(createGroupProducePromises(flushResults, stores.ingestionOutputs))
    }
    await stores.groupStore.shutdown()
}
