import { Counter, Gauge, Histogram } from 'prom-client'

import { AppMetricsOutput, LOG_ENTRIES_OUTPUT, LogEntriesOutput } from '~/common/outputs'
import { IngestionOutputs } from '~/common/outputs/ingestion-outputs'
import { AppMetricsAggregator } from '~/common/services/app-metrics-aggregator'
import { safeClickhouseString } from '~/common/utils/db/utils'
import { logger } from '~/common/utils/logger'
import { captureException } from '~/common/utils/posthog'
import type { TeamManager } from '~/common/utils/team-manager'
import { InternalLogsProducer, InternalLogsProducerConfig } from '~/logs/internal-logs-producer'

import type { CdpConfig } from '../../config'
import { HIDDEN_OUTPUT_MESSAGE, hidesInvocationOutput } from '../../read-guarded-internal-events'
import {
    CyclotronJobInvocationHogFlow,
    CyclotronJobInvocationHogFunction,
    CyclotronJobInvocationResult,
    LogEntry,
    LogEntrySerialized,
    MetricLogSource,
    MinimalAppMetric,
} from '../../types'
import { fixLogDeduplication } from '../../utils'

const counterHogFunctionMetric = new Counter({
    name: 'cdp_hog_function_metric',
    help: 'A function invocation was evaluated with an outcome',
    labelNames: ['metric_kind', 'metric_name'],
})

export const hogFunctionExecutionTimeSummary = new Histogram({
    name: 'cdp_hog_function_duration',
    help: 'Processing time of hog function execution by kind',
    labelNames: ['kind'],
})

const hogFunctionMonitoringPendingMessages = new Gauge({
    name: 'cdp_hog_function_monitoring_pending_messages',
    help: 'Number of log entries queued and waiting to be flushed to Kafka. App-metric backlog is tracked separately by app_metrics_aggregator_queued_total / app_metrics_aggregator_flushed_total. High values indicate accumulation and potential memory leak.',
})

const hogFunctionMonitoringFlushDuration = new Histogram({
    name: 'cdp_hog_function_monitoring_flush_duration_seconds',
    help: 'Wall time of one flush of queued app metrics and log entries',
    buckets: [0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10],
})

export type MonitoringOutput = AppMetricsOutput | LogEntriesOutput

export const HOG_FLOW_VERSION_APP_SOURCE = 'hog_flow_version'

export const versionedAppSourceId = (flowId: string, version: number): string => `${flowId}/${version}`

export const isHogFunctionResult = (
    result: CyclotronJobInvocationResult
): result is CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction> => {
    return 'hogFunction' in result.invocation
}

export const isHogFlowResult = (
    result: CyclotronJobInvocationResult
): result is CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow> => {
    return 'hogFlow' in result.invocation
}

const INTERNAL_LOGS_DRAIN_TIMEOUT_MS = 10_000

const HOG_FUNCTION_TRANSFORMATIONS_SWITCH = 'hog_function_transformations'

export function parseInternalLogsSources(value: string): Set<string> {
    return new Set(
        value
            .split(',')
            .map((source) => source.trim())
            .filter(Boolean)
    )
}

export type TransformationsMonitoringConfig = Pick<CdpConfig, 'CDP_INTERNAL_LOGS_SOURCES'> & InternalLogsProducerConfig

export function createTransformationsMonitoringService(
    outputs: IngestionOutputs<MonitoringOutput>,
    config: TransformationsMonitoringConfig,
    teamManager: Pick<TeamManager, 'getTeam'>
): HogFunctionMonitoringService {
    const enabled = parseInternalLogsSources(config.CDP_INTERNAL_LOGS_SOURCES).has(HOG_FUNCTION_TRANSFORMATIONS_SWITCH)
    return enabled
        ? new HogFunctionMonitoringService(
              outputs,
              new InternalLogsProducer(config, teamManager),
              new Set(['hog_function'])
          )
        : new HogFunctionMonitoringService(outputs)
}

export class HogFunctionMonitoringService {
    queuedLogMessages: LogEntrySerialized[] = []

    private appMetricsAggregator: AppMetricsAggregator

    constructor(
        private outputs: IngestionOutputs<MonitoringOutput>,
        private internalLogsProducer?: InternalLogsProducer,
        private internalLogsSources: ReadonlySet<string> = new Set()
    ) {
        this.appMetricsAggregator = new AppMetricsAggregator(outputs)
    }

    async stop(): Promise<void> {
        await this.internalLogsProducer?.drain(INTERNAL_LOGS_DRAIN_TIMEOUT_MS)
    }

    async flush() {
        const end = hogFunctionMonitoringFlushDuration.startTimer()
        const messages = [...this.queuedLogMessages]
        this.queuedLogMessages = []
        hogFunctionMonitoringPendingMessages.set(0)

        try {
            this.internalLogsProducer?.flush()
        } catch (error) {
            captureException(error)
        }

        await Promise.all([
            this.appMetricsAggregator.flush().catch((error) => {
                logger.error('⚠️', `failed to flush app metrics: ${error}`, { error: String(error) })
                captureException(error)
            }),
            ...messages.map((x) => {
                const value = x ? Buffer.from(safeClickhouseString(JSON.stringify(x))) : null
                return this.outputs
                    .produce(LOG_ENTRIES_OUTPUT, {
                        key: null,
                        value,
                    })
                    .catch((error) => {
                        logger.error('⚠️', `failed to produce log entry: ${error}`, {
                            error: String(error),
                            messageLength: value?.length,
                        })

                        captureException(error)
                    })
            }),
        ]).finally(end)
    }

    queueAppMetric(metric: MinimalAppMetric, source: MetricLogSource) {
        counterHogFunctionMetric
            .labels(metric.metric_kind, metric.prometheus_metric_name ?? metric.metric_name)
            .inc(metric.count)

        this.appMetricsAggregator.queue({
            team_id: metric.team_id,
            app_source: source,
            app_source_id: metric.app_source_id,
            instance_id: metric.instance_id,
            metric_kind: metric.metric_kind,
            metric_name: metric.metric_name,
            count: metric.count,
            timestamp: metric.timestamp,
        })

        if (source === 'hog_flow' && typeof metric.app_source_version?.version === 'number') {
            this.appMetricsAggregator.queue({
                team_id: metric.team_id,
                app_source: HOG_FLOW_VERSION_APP_SOURCE,
                app_source_id: versionedAppSourceId(metric.app_source_version.id, metric.app_source_version.version),
                instance_id: metric.instance_id,
                metric_kind: metric.metric_kind,
                metric_name: metric.metric_name,
                count: metric.count,
                timestamp: metric.timestamp,
            })
        }
    }

    queueAppMetrics(metrics: MinimalAppMetric[], source: MetricLogSource) {
        metrics.forEach((metric) => this.queueAppMetric(metric, source))
    }

    queueLogs(logEntries: LogEntry[], source: MetricLogSource, { aboutInternalLogs = false } = {}) {
        const sourcedLogEntries = logEntries.map((logEntry) => ({
            ...logEntry,
            log_source: source,
        }))
        const logs = fixLogDeduplication(sourcedLogEntries)

        logs.forEach((logEntry) => {
            this.queuedLogMessages.push(logEntry)
        })
        hogFunctionMonitoringPendingMessages.set(this.queuedLogMessages.length)

        if (!this.internalLogsSources.has(source)) {
            return
        }
        if (aboutInternalLogs) {
            this.internalLogsProducer?.skipLooping(source, sourcedLogEntries)
        } else {
            this.internalLogsProducer?.enqueue(source, sourcedLogEntries)
        }
    }

    queueInvocationResults(results: CyclotronJobInvocationResult[]): void {
        for (const result of results) {
            const source = 'hogFunction' in result.invocation ? 'hog_function' : 'hog_flow'
            const logSourceId = result.invocation.parentRunId
                ? result.invocation.parentRunId
                : result.invocation.functionId
            const appSourceVersion = isHogFlowResult(result)
                ? { id: result.invocation.hogFlow.id, version: result.invocation.hogFlow.version }
                : undefined

            const hideOutput = hidesInvocationOutput(result.invocation)
            this.queueLogs(
                result.logs.map((logEntry) => ({
                    ...logEntry,
                    ...(hideOutput ? { message: HIDDEN_OUTPUT_MESSAGE } : {}),
                    team_id: result.invocation.teamId,
                    log_source: source,
                    log_source_id: logSourceId,
                    instance_id: result.invocation.id,
                })),
                source
            )

            if (result.metrics) {
                this.queueAppMetrics(
                    appSourceVersion !== undefined
                        ? result.metrics.map((metric) => ({ app_source_version: appSourceVersion, ...metric }))
                        : result.metrics,
                    source
                )
            }

            if ((result.finished || result.error) && !result.canceled) {
                const timings = isHogFunctionResult(result) ? (result.invocation.state?.timings ?? []) : []
                for (const timing of timings) {
                    hogFunctionExecutionTimeSummary.labels({ kind: timing.kind }).observe(timing.duration_ms)
                }

                this.queueAppMetric(
                    {
                        team_id: result.invocation.teamId,
                        app_source_id: result.invocation.parentRunId ?? result.invocation.functionId,
                        metric_kind: result.error ? 'failure' : 'success',
                        metric_name: result.error ? 'failed' : 'succeeded',
                        count: 1,
                        app_source_version: appSourceVersion,
                    },
                    source
                )
            }
        }
    }
}
