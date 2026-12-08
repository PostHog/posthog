import { GroupReadRepository } from '~/common/groups/repositories/group-repository.interface'
import { RedisV2 } from '~/common/redis/redis-v2'
import { QuotaLimiting } from '~/common/services/quota-limiting.service'
import { GeoIPService } from '~/common/utils/geoip'
import { logger } from '~/common/utils/logger'
import { failureToThrow, settleAll } from '~/common/utils/settle-all'

import type { CommonConfig } from '../../common/config'
import { HealthCheckResult, PluginServerService, Team, TeamId } from '../../types'
import {
    CdpCoreServicesConfig,
    CdpCoreServicesDeps,
    CdpOutputs,
    CdpValkeyShadowPools,
    createCdpCoreServices,
} from '../cdp-services'
import type { CdpConfig } from '../config'
import { HogFlow } from '../schema/hogflow'
import { InvocationFailureSink } from '../services/dead-letter/cdp-dead-letter.service'
import { HogExecutorAsyncService } from '../services/hog-executor-async.service'
import {
    HogFlowInvocationPipeline,
    HogFlowInvocationPipelineConfig,
} from '../services/hog-flow-invocation-pipeline.service'
import {
    HogFunctionInvocationPipeline,
    HogFunctionInvocationPipelineConfig,
} from '../services/hog-function-invocation-pipeline.service'
import { HogInputsService } from '../services/hog-inputs.service'
import { HogFlowExecutorService } from '../services/hogflows/hogflow-executor.service'
import { HogFlowFunctionsService } from '../services/hogflows/hogflow-functions.service'
import { HogFlowInvocationRunner } from '../services/hogflows/hogflow-invocation-runner.service'
import { HogFlowManagerService, HogFlowTriggerType } from '../services/hogflows/hogflow-manager.service'
import { shouldBlockHogFlowDueToQuota } from '../services/hogflows/hogflow-quota-limiting'
import { InvocationResultsService } from '../services/invocation-results.service'
import { LegacyPluginExecutorService } from '../services/legacy-plugin-executor.service'
import { GroupsManagerService } from '../services/managers/groups-manager.service'
import { HiddenPropertiesManagerService } from '../services/managers/hidden-properties-manager.service'
import { HogFunctionManagerService } from '../services/managers/hog-function-manager.service'
import { HogFunctionTemplateManagerService } from '../services/managers/hog-function-template-manager.service'
import { PersonsManagerService } from '../services/managers/persons-manager.service'
import { RecipientsManagerService } from '../services/managers/recipients-manager.service'
import { EmailTrackingService } from '../services/messaging/email-tracking.service'
import { EmailService } from '../services/messaging/email.service'
import { RecipientPreferencesService } from '../services/messaging/recipient-preferences.service'
import { HogFunctionMonitoringService } from '../services/monitoring/hog-function-monitoring.service'
import { HogMaskerService } from '../services/monitoring/hog-masker.service'
import { HogWatcherService } from '../services/monitoring/hog-watcher.service'
import { WorkflowsActivationReporter } from '../services/monitoring/workflows-activation-reporter'
import { NativeDestinationExecutorService } from '../services/native-destination-executor.service'
import {
    OrganizationAdmission,
    createOrganizationAdmission,
    parseLookupTimeoutMs,
} from '../services/organization-admission'
import { SegmentDestinationExecutorService } from '../services/segment-destination-executor.service'
import { CdpUsageReporterService } from '../services/usage/cdp-usage-reporter.service'
import { HogFunctionType, HogFunctionTypeType } from '../types'

/** `hogFlows` holds only the trigger types asked for, if any; `hasHogFlows` counts a flow of any trigger type. */
export type TeamWork = { team: Team; hogFunctions: HogFunctionType[]; hogFlows: HogFlow[]; hasHogFlows: boolean }

export type CdpConsumerBaseConfig = CdpCoreServicesConfig &
    Pick<CommonConfig, 'KAFKA_CLIENT_RACK'> &
    Pick<
        CdpConfig,
        | 'CDP_OVERFLOW_QUEUE_ENABLED'
        | 'CDP_DEACTIVATED_ORGANIZATIONS_MODE'
        | 'CDP_DEACTIVATED_ORGANIZATIONS_LOOKUP_TIMEOUT_MS'
    >

export interface CdpConsumerBaseDeps extends CdpCoreServicesDeps {
    geoipService: GeoIPService
    groupRepository: GroupReadRepository
    quotaLimiting: QuotaLimiting
}

export interface TeamIDWithConfig {
    teamId: TeamId | null
    consoleLogIngestionEnabled: boolean
}

type Build = { release: () => Promise<void> }

export abstract class CdpConsumerBase<TConfig extends CdpConsumerBaseConfig = CdpConsumerBaseConfig> {
    redis: RedisV2
    valkeyShadow: CdpValkeyShadowPools
    isStopping = false

    hogExecutorAsync: HogExecutorAsyncService
    hogInputsService: HogInputsService
    hogFlowExecutor: HogFlowExecutorService
    hogFlowInvocationRunner: HogFlowInvocationRunner
    hogMasker: HogMaskerService
    hogWatcher: HogWatcherService
    hogWatcherMirror: HogWatcherService

    groupsManager: GroupsManagerService
    hogFlowManager: HogFlowManagerService
    hogFunctionManager: HogFunctionManagerService
    hiddenPropertiesManager: HiddenPropertiesManagerService
    hogFunctionTemplateManager: HogFunctionTemplateManagerService
    hogFlowFunctionsService: HogFlowFunctionsService
    personsManager: PersonsManagerService
    recipientsManager: RecipientsManagerService

    emailService: EmailService
    emailTrackingService: EmailTrackingService
    hogFunctionMonitoringService: HogFunctionMonitoringService
    workflowsActivationReporter: WorkflowsActivationReporter
    cdpUsageReporter: CdpUsageReporterService
    invocationResultsService: InvocationResultsService
    nativeDestinationExecutorService: NativeDestinationExecutorService
    pluginDestinationExecutorService: LegacyPluginExecutorService
    recipientPreferencesService: RecipientPreferencesService
    segmentDestinationExecutorService: SegmentDestinationExecutorService
    organizationAdmission: OrganizationAdmission

    protected outputs: CdpOutputs
    protected abstract name: string

    constructor(
        protected config: TConfig,
        protected deps: CdpConsumerBaseDeps
    ) {
        const services = createCdpCoreServices(config, deps)

        this.redis = services.redis
        this.valkeyShadow = services.valkeyShadow
        this.hogFunctionManager = services.hogFunctionManager
        this.hiddenPropertiesManager = services.hiddenPropertiesManager
        this.hogFlowManager = services.hogFlowManager
        this.hogWatcher = services.hogWatcher
        this.hogWatcherMirror = services.hogWatcherMirror
        this.hogExecutorAsync = services.hogExecutorAsync
        this.hogInputsService = services.hogInputsService
        this.hogFunctionTemplateManager = services.hogFunctionTemplateManager
        this.hogFlowFunctionsService = services.hogFlowFunctionsService
        this.personsManager = services.personsManager
        this.recipientsManager = services.recipientsManager
        this.recipientPreferencesService = services.recipientPreferencesService
        this.hogFlowExecutor = services.hogFlowExecutor
        this.hogFlowInvocationRunner = services.hogFlowInvocationRunner
        this.emailService = services.emailService
        this.emailTrackingService = services.emailTrackingService
        this.hogFunctionMonitoringService = services.hogFunctionMonitoringService
        this.workflowsActivationReporter = services.workflowsActivationReporter
        this.cdpUsageReporter = services.cdpUsageReporter
        this.invocationResultsService = services.invocationResultsService
        this.nativeDestinationExecutorService = services.nativeDestinationExecutorService
        this.segmentDestinationExecutorService = services.segmentDestinationExecutorService
        this.outputs = services.outputs

        // Base-only services
        this.hogMasker = new HogMaskerService(services.redis, services.valkeyShadow.writer)
        this.groupsManager = new GroupsManagerService(deps.teamManager, deps.groupRepository)
        this.pluginDestinationExecutorService = new LegacyPluginExecutorService(deps.postgres, deps.geoipService)
        this.organizationAdmission = createOrganizationAdmission(
            config.CDP_DEACTIVATED_ORGANIZATIONS_MODE,
            deps.postgres,
            parseLookupTimeoutMs(config.CDP_DEACTIVATED_ORGANIZATIONS_LOOKUP_TIMEOUT_MS)
        )
    }

    public get service(): PluginServerService {
        return {
            id: this.name,
            onShutdown: async () => await this.stop(),
            healthcheck: () => this.isHealthy(),
        }
    }

    protected createHogFunctionInvocationPipeline(
        config: HogFunctionInvocationPipelineConfig,
        deadLetterService?: InvocationFailureSink
    ): HogFunctionInvocationPipeline {
        return new HogFunctionInvocationPipeline(config, {
            organizationAdmission: this.organizationAdmission,
            hogFunctionManager: this.hogFunctionManager,
            hiddenPropertiesManager: this.hiddenPropertiesManager,
            hogInputsService: this.hogInputsService,
            hogWatcher: this.hogWatcher,
            hogWatcherMirror: this.hogWatcherMirror,
            hogMasker: this.hogMasker,
            hogFunctionMonitoringService: this.hogFunctionMonitoringService,
            cdpUsageReporter: this.cdpUsageReporter,
            quotaLimiting: this.deps.quotaLimiting,
            redis: this.redis,
            valkeyShadow: this.valkeyShadow,
            deadLetterService,
        })
    }

    protected createHogFlowInvocationPipeline(
        config: HogFlowInvocationPipelineConfig,
        deadLetterService?: InvocationFailureSink
    ): HogFlowInvocationPipeline {
        return new HogFlowInvocationPipeline(config, {
            consumerName: this.name,
            organizationAdmission: this.organizationAdmission,
            hogFlowManager: this.hogFlowManager,
            hogFlowExecutor: this.hogFlowExecutor,
            hogWatcher: this.hogWatcher,
            hogWatcherMirror: this.hogWatcherMirror,
            hogMasker: this.hogMasker,
            hogFunctionMonitoringService: this.hogFunctionMonitoringService,
            workflowsActivationReporter: this.workflowsActivationReporter,
            quotaLimiting: this.deps.quotaLimiting,
            redis: this.redis,
            valkeyShadow: this.valkeyShadow,
            deadLetterService,
        })
    }

    /**
     * Builds run in parallel and each writes masking claims as it goes. When one fails the batch is retried,
     * so the builds that succeeded release their claims, or the retry masks their invocations as duplicates.
     */
    protected async buildAllOrRelease<A extends Build, B extends Build>(
        builds: [Promise<A>, Promise<B>]
    ): Promise<[A, B]> {
        const [a, b] = await Promise.allSettled(builds)
        if (a.status === 'fulfilled' && b.status === 'fulfilled') {
            return [a.value, b.value]
        }
        const settled = [a, b]
        await Promise.allSettled(
            settled.flatMap((build) => (build.status === 'fulfilled' ? [build.value.release()] : []))
        )
        const failures = settled.flatMap((build) => (build.status === 'rejected' ? [build.reason] : []))
        throw failureToThrow(failures)
    }

    /** The team, or null when it has no hog function of these types and no hog flow. */
    protected async loadTeamWithHogFunctionsOrFlows(
        teamId: TeamId,
        hogTypes: HogFunctionTypeType[]
    ): Promise<Team | null> {
        return (await this.loadTeamWithHogFunctionsAndFlowIds(teamId, hogTypes))?.team ?? null
    }

    protected async loadTeamWork(
        teamId: TeamId,
        hogTypes: HogFunctionTypeType[],
        hogFlowTriggerTypes: readonly HogFlowTriggerType[] | undefined
    ): Promise<TeamWork | null> {
        // Settles every read before it fails, so a read that hangs while its sibling fails fast is
        // waited on here. A held batch would otherwise read again and add a waiter on each attempt.
        const [loaded, hogFlows] = await settleAll([
            this.loadTeamWithHogFunctionsAndFlowIds(teamId, hogTypes),
            this.hogFlowManager.getHogFlowsForTeam(teamId, hogFlowTriggerTypes),
        ])
        return loaded ? { ...loaded, hogFlows } : null
    }

    private async loadTeamWithHogFunctionsAndFlowIds(
        teamId: TeamId,
        hogTypes: HogFunctionTypeType[]
    ): Promise<Omit<TeamWork, 'hogFlows'> | null> {
        const [hogFunctions, hogFlowIds, team] = await settleAll([
            this.hogFunctionManager.getHogFunctionsForTeam(teamId, hogTypes),
            this.hogFlowManager.getHogFlowIdsForTeams([teamId]),
            this.deps.teamManager.getTeam(teamId),
        ])
        const hasHogFlows = (hogFlowIds[teamId]?.length ?? 0) > 0
        return team && (hogFunctions.length || hasHogFlows) ? { team, hogFunctions, hasHogFlows } : null
    }

    protected isHogFlowQuotaLimited(hogFlow: HogFlow): Promise<boolean> {
        return shouldBlockHogFlowDueToQuota(
            { teamId: hogFlow.team_id, functionId: hogFlow.id, hogFlow },
            {
                quotaLimiting: this.deps.quotaLimiting,
                hogFunctionMonitoringService: this.hogFunctionMonitoringService,
                workflowsActivationReporter: this.workflowsActivationReporter,
            }
        )
    }

    public async start(): Promise<void> {
        // Outputs are resolved in the constructor via `createCdpCoreServices` — no
        // per-consumer producer lifecycle. The outer server owns producer shutdown
        // through `cdpProducerRegistry.disconnectAll()`.
    }

    public async stop(): Promise<void> {
        logger.info('🔁', `${this.name} - stopping`)
        this.isStopping = true
        // Billing records live only in memory until they are sent, so a graceful stop drains them.
        await this.cdpUsageReporter.shutdown()
        // Release the per-consumer conversion-watcher pool created in createCdpCoreServices, so
        // graceful shutdown frees its cyclotron connections like the other cyclotron pools do.
        await this.invocationResultsService.stop()
        logger.info('👍', `${this.name} - stopped!`)
    }

    public abstract isHealthy(): HealthCheckResult
}
