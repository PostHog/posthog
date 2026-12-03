import { PluginServerMode } from '~/common/config'

import type { NodeServer } from './base-server'

export type NodeServerClass = new () => NodeServer

// Each process runs one server, so it imports only that server's module. A static import of every server would load
// all of their dependencies into every process, holding memory for code it never runs.
export async function loadServerClass(mode: PluginServerMode | null): Promise<NodeServerClass> {
    switch (mode) {
        case PluginServerMode.ingestion_v2:
        case PluginServerMode.ingestion_v2_combined:
            return (await import('~/servers/ingestion-general-server.js')).IngestionGeneralServer
        case PluginServerMode.ingestion_api:
            return (await import('~/servers/ingestion-api-server.js')).IngestionApiServer
        case PluginServerMode.recordings_blob_ingestion_v2:
        case PluginServerMode.recordings_blob_ingestion_v2_overflow:
            return (await import('~/servers/ingestion-session-replay-server.js')).IngestionSessionReplayServer
        case PluginServerMode.recordings_blob_ingestion_v2_ml_mirror:
            return (await import('~/servers/ingestion-session-replay-ml-mirror-server.js'))
                .IngestionSessionReplayMlMirrorServer
        case PluginServerMode.recordings_blob_ingestion_v2_ml_parquet_sink:
            return (await import('~/servers/ingestion-session-replay-ml-parquet-sink-server.js'))
                .IngestionSessionReplayMlParquetSinkServer
        case PluginServerMode.recordings_blob_ingestion_v2_ml_image_scrub:
            return (await import('~/servers/ingestion-session-replay-ml-image-scrub-server.js'))
                .IngestionSessionReplayMlImageScrubServer
        case PluginServerMode.recordings_blob_ingestion_v2_ml_image_scrub_dlq_replay:
            return (await import('~/servers/ingestion-session-replay-ml-image-scrub-dlq-replay-server.js'))
                .IngestionSessionReplayMlImageScrubDlqReplayServer
        case PluginServerMode.recordings_blob_ingestion_v2_ml_image_fetch:
            return (await import('~/servers/ingestion-session-replay-ml-image-fetch-server.js'))
                .IngestionSessionReplayMlImageFetchServer
        case PluginServerMode.recordings_blob_ingestion_v2_ml_image_fetch_retry:
            return (await import('~/servers/ingestion-session-replay-ml-image-fetch-retry-server.js'))
                .IngestionSessionReplayMlImageFetchRetryServer
        case PluginServerMode.ai_research_v4_image_fetch:
            return (await import('~/servers/ai-research-v4-image-fetch-server.js')).AiResearchV4ImageFetchServer
        case PluginServerMode.ai_research_v4_image_fetch_retry:
            return (await import('~/servers/ai-research-v4-image-fetch-server.js')).AiResearchV4ImageFetchRetryServer
        case PluginServerMode.recording_api:
            return (await import('~/servers/recording-api-server.js')).RecordingApiServer
        case PluginServerMode.ingestion_error_tracking:
            return (await import('~/servers/error-tracking-server.js')).ErrorTrackingServer
        case PluginServerMode.ingestion_logs:
            return (await import('~/servers/ingestion-logs-server.js')).IngestionLogsServer
        case PluginServerMode.ingestion_metrics:
            return (await import('~/servers/ingestion-metrics-server.js')).IngestionMetricsServer
        case PluginServerMode.ingestion_traces:
            return (await import('~/servers/ingestion-traces-server.js')).IngestionTracesServer
        case PluginServerMode.push_api:
            return (await import('~/servers/push-api-server.js')).PushApiServer
        default:
            // CDP modes, evaluation scheduler, local dev (null), local-cdp
            return (await import('~/server.js')).PluginServer
    }
}
