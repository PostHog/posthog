// Must stay the first import, so that no dependency runs before the prototypes are sealed. The import order in
// .prettierrc keeps it first.
import '~/common/utils/seal-intrinsics'

import '~/common/utils/runtime-audit'

// NOTE: Keep these as ~ imports as we can validate the build output this way
import { defaultConfig, overrideConfigWithEnv } from '~/common/config/config'
import { initMetrics } from '~/common/metrics/otel-metrics'
import { initTracing } from '~/common/tracing/otel'
import { logger } from '~/common/utils/logger'
import { captureException, initSuperProperties, shutdown as posthogShutdown } from '~/common/utils/posthog'
import { delay } from '~/common/utils/utils'
import { createServer } from '~/create-server'
import { getDefaultIngestionConsumerConfig } from '~/ingestion/config'
import { onShutdown } from '~/lifecycle'

const STARTUP_FAILURE_FLUSH_TIMEOUT_MS = 5_000

async function exitOnStartupFailure(error: unknown): Promise<void> {
    const deadline = delay(STARTUP_FAILURE_FLUSH_TIMEOUT_MS)
    const reports = [
        () =>
            logger.error('💥', 'Server failed to start', {
                error: error instanceof Error ? error.stack : String(error),
            }),
        () => captureException(error, { extra: { detected_at: 'index.ts startup' } }),
        () => posthogShutdown(),
        () => onShutdown(),
    ]
    try {
        await Promise.race([Promise.allSettled(reports.map((report) => Promise.try(report))), deadline])
    } finally {
        process.exit(1)
    }
}

initTracing()
initMetrics()
const { PLUGIN_SERVER_EVENTS_INGESTION_PIPELINE } = overrideConfigWithEnv(getDefaultIngestionConsumerConfig())
initSuperProperties(PLUGIN_SERVER_EVENTS_INGESTION_PIPELINE)
createServer(defaultConfig.PLUGIN_SERVER_MODE)
    .then((server) => server.start())
    .catch(exitOnStartupFailure)
