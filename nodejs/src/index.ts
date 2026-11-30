// Must stay the first import, so that no dependency runs before the prototypes are sealed. The import order in
// .prettierrc keeps it first.
import '~/common/utils/seal-intrinsics'

// NOTE: Keep these as ~ imports as we can validate the build output this way
import { PluginServerMode } from '~/common/config'
import { defaultConfig, overrideConfigWithEnv } from '~/common/config/config'
import { initMetrics } from '~/common/metrics/otel-metrics'
import { initTracing } from '~/common/tracing/otel'
import { initSuperProperties } from '~/common/utils/posthog'
import { getDefaultIngestionConsumerConfig } from '~/ingestion/config'
import type { NodeServer } from '~/servers/base-server'

// Each process runs one server, so each case requires only its own server module. A static import of every
// server would load all of their dependencies into every process, holding heap for code it never runs.
function createServer(): NodeServer {
    const { PLUGIN_SERVER_EVENTS_INGESTION_PIPELINE } = overrideConfigWithEnv(getDefaultIngestionConsumerConfig())
    initSuperProperties(PLUGIN_SERVER_EVENTS_INGESTION_PIPELINE)

    switch (defaultConfig.PLUGIN_SERVER_MODE) {
        case PluginServerMode.ingestion_v2:
        case PluginServerMode.ingestion_v2_combined:
            return new (
                require('~/servers/ingestion-general-server') as typeof import('~/servers/ingestion-general-server')
            ).IngestionGeneralServer()

        case PluginServerMode.ingestion_api:
            return new (
                require('~/servers/ingestion-api-server') as typeof import('~/servers/ingestion-api-server')
            ).IngestionApiServer()

        case PluginServerMode.recordings_blob_ingestion_v2:
        case PluginServerMode.recordings_blob_ingestion_v2_overflow:
            return new (
                require('~/servers/ingestion-session-replay-server') as typeof import('~/servers/ingestion-session-replay-server')
            ).IngestionSessionReplayServer()

        case PluginServerMode.recordings_blob_ingestion_v2_ml_mirror:
            return new (
                require('~/servers/ingestion-session-replay-ml-mirror-server') as typeof import('~/servers/ingestion-session-replay-ml-mirror-server')
            ).IngestionSessionReplayMlMirrorServer()

        case PluginServerMode.recordings_blob_ingestion_v2_ml_parquet_sink:
            return new (
                require('~/servers/ingestion-session-replay-ml-parquet-sink-server') as typeof import('~/servers/ingestion-session-replay-ml-parquet-sink-server')
            ).IngestionSessionReplayMlParquetSinkServer()

        case PluginServerMode.recordings_blob_ingestion_v2_ml_image_scrub:
            return new (
                require('~/servers/ingestion-session-replay-ml-image-scrub-server') as typeof import('~/servers/ingestion-session-replay-ml-image-scrub-server')
            ).IngestionSessionReplayMlImageScrubServer()

        case PluginServerMode.recordings_blob_ingestion_v2_ml_image_scrub_dlq_replay:
            return new (
                require('~/servers/ingestion-session-replay-ml-image-scrub-dlq-replay-server') as typeof import('~/servers/ingestion-session-replay-ml-image-scrub-dlq-replay-server')
            ).IngestionSessionReplayMlImageScrubDlqReplayServer()

        case PluginServerMode.recordings_blob_ingestion_v2_ml_image_fetch:
            return new (
                require('~/servers/ingestion-session-replay-ml-image-fetch-server') as typeof import('~/servers/ingestion-session-replay-ml-image-fetch-server')
            ).IngestionSessionReplayMlImageFetchServer()

        case PluginServerMode.recordings_blob_ingestion_v2_ml_image_fetch_retry:
            return new (
                require('~/servers/ingestion-session-replay-ml-image-fetch-retry-server') as typeof import('~/servers/ingestion-session-replay-ml-image-fetch-retry-server')
            ).IngestionSessionReplayMlImageFetchRetryServer()

        case PluginServerMode.ai_research_v4_image_fetch:
            return new (
                require('~/servers/ai-research-v4-image-fetch-server') as typeof import('~/servers/ai-research-v4-image-fetch-server')
            ).AiResearchV4ImageFetchServer()

        case PluginServerMode.ai_research_v4_image_fetch_retry:
            return new (
                require('~/servers/ai-research-v4-image-fetch-server') as typeof import('~/servers/ai-research-v4-image-fetch-server')
            ).AiResearchV4ImageFetchRetryServer()

        case PluginServerMode.recording_api:
            return new (
                require('~/servers/recording-api-server') as typeof import('~/servers/recording-api-server')
            ).RecordingApiServer()

        case PluginServerMode.ingestion_error_tracking:
            return new (
                require('~/servers/error-tracking-server') as typeof import('~/servers/error-tracking-server')
            ).ErrorTrackingServer()

        case PluginServerMode.ingestion_logs:
            return new (
                require('~/servers/ingestion-logs-server') as typeof import('~/servers/ingestion-logs-server')
            ).IngestionLogsServer()

        case PluginServerMode.ingestion_metrics:
            return new (
                require('~/servers/ingestion-metrics-server') as typeof import('~/servers/ingestion-metrics-server')
            ).IngestionMetricsServer()

        case PluginServerMode.ingestion_traces:
            return new (
                require('~/servers/ingestion-traces-server') as typeof import('~/servers/ingestion-traces-server')
            ).IngestionTracesServer()

        case PluginServerMode.push_api:
            return new (
                require('~/servers/push-api-server') as typeof import('~/servers/push-api-server')
            ).PushApiServer()

        default:
            // CDP modes, evaluation scheduler, local dev (null), local-cdp
            return new (require('~/server') as typeof import('~/server')).PluginServer()
    }
}

initTracing()
initMetrics()
const server = createServer()
void server.start()
