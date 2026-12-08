// NOTE: Keep these as ~ imports as we can validate the build output this way
import { getPluginServerCapabilities } from '~/capabilities'
import { PluginServerMode } from '~/common/config'
import { defaultConfig } from '~/common/config/config'
import { PluginServer, loadEvaluationScheduler } from '~/server'
import {
    AiResearchV4ImageFetchRetryServer,
    AiResearchV4ImageFetchServer,
} from '~/servers/ai-research-v4-image-fetch-server'
import { NodeServer } from '~/servers/base-server'
import { ErrorTrackingServer } from '~/servers/error-tracking-server'
import { IngestionApiServer } from '~/servers/ingestion-api-server'
import { IngestionGeneralServer } from '~/servers/ingestion-general-server'
import { IngestionSessionReplayMlImageFetchRetryServer } from '~/servers/ingestion-session-replay-ml-image-fetch-retry-server'
import { IngestionSessionReplayMlImageFetchServer } from '~/servers/ingestion-session-replay-ml-image-fetch-server'
import { IngestionSessionReplayMlImageScrubDlqReplayServer } from '~/servers/ingestion-session-replay-ml-image-scrub-dlq-replay-server'
import { IngestionSessionReplayMlImageScrubServer } from '~/servers/ingestion-session-replay-ml-image-scrub-server'
import { IngestionSessionReplayMlMirrorServer } from '~/servers/ingestion-session-replay-ml-mirror-server'
import { IngestionSessionReplayMlParquetSinkServer } from '~/servers/ingestion-session-replay-ml-parquet-sink-server'
import { IngestionSessionReplayServer } from '~/servers/ingestion-session-replay-server'
import { PushApiServer } from '~/servers/push-api-server'
import { RecordingApiServer } from '~/servers/recording-api-server'

export async function createServer(mode: PluginServerMode | null): Promise<NodeServer> {
    switch (mode) {
        case PluginServerMode.ingestion_v2:
            return new IngestionGeneralServer()

        case PluginServerMode.ingestion_api:
            return new IngestionApiServer()

        case PluginServerMode.recordings_blob_ingestion_v2:
        case PluginServerMode.recordings_blob_ingestion_v2_overflow:
            return new IngestionSessionReplayServer()

        case PluginServerMode.recordings_blob_ingestion_v2_ml_mirror:
            return new IngestionSessionReplayMlMirrorServer()

        case PluginServerMode.recordings_blob_ingestion_v2_ml_parquet_sink:
            return new IngestionSessionReplayMlParquetSinkServer()

        case PluginServerMode.recordings_blob_ingestion_v2_ml_image_scrub:
            return new IngestionSessionReplayMlImageScrubServer()

        case PluginServerMode.recordings_blob_ingestion_v2_ml_image_scrub_dlq_replay:
            return new IngestionSessionReplayMlImageScrubDlqReplayServer()

        case PluginServerMode.recordings_blob_ingestion_v2_ml_image_fetch:
            return new IngestionSessionReplayMlImageFetchServer()

        case PluginServerMode.recordings_blob_ingestion_v2_ml_image_fetch_retry:
            return new IngestionSessionReplayMlImageFetchRetryServer()

        case PluginServerMode.ai_research_v4_image_fetch:
            return new AiResearchV4ImageFetchServer()

        case PluginServerMode.ai_research_v4_image_fetch_retry:
            return new AiResearchV4ImageFetchRetryServer()

        case PluginServerMode.recording_api:
            return new RecordingApiServer()

        case PluginServerMode.ingestion_error_tracking:
            return new ErrorTrackingServer()

        case PluginServerMode.ingestion_logs: {
            const { IngestionLogsServer } = await import('~/servers/ingestion-logs-server.js')
            return new IngestionLogsServer()
        }

        case PluginServerMode.ingestion_metrics: {
            const { IngestionMetricsServer } = await import('~/servers/ingestion-metrics-server.js')
            return new IngestionMetricsServer()
        }

        case PluginServerMode.ingestion_traces: {
            const { IngestionTracesServer } = await import('~/servers/ingestion-traces-server.js')
            return new IngestionTracesServer()
        }

        case PluginServerMode.push_api:
            return new PushApiServer()

        default:
            // CDP modes, local dev (null), local-cdp
            if (getPluginServerCapabilities({ ...defaultConfig, PLUGIN_SERVER_MODE: mode }).evaluationScheduler) {
                await loadEvaluationScheduler()
            }
            return new PluginServer()
    }
}
