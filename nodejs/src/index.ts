// Must stay the first import, so that no dependency runs before the prototypes are sealed. The import order in
// .prettierrc keeps it first.
import '~/common/utils/seal-intrinsics'

// NOTE: Keep these as ~ imports as we can validate the build output this way
import { defaultConfig, overrideConfigWithEnv } from '~/common/config/config'
import { initMetrics } from '~/common/metrics/otel-metrics'
import { initTracing } from '~/common/tracing/otel'
import { initSuperProperties } from '~/common/utils/posthog'
import { getDefaultIngestionConsumerConfig } from '~/ingestion/config'
import { loadServerClass } from '~/servers/load-server'

async function main(): Promise<void> {
    // Load the server module before tracing starts, so auto-instrumentation patches the same libraries it did when
    // every server was imported statically.
    const ServerClass = await loadServerClass(defaultConfig.PLUGIN_SERVER_MODE)

    initTracing()
    initMetrics()

    const { PLUGIN_SERVER_EVENTS_INGESTION_PIPELINE } = overrideConfigWithEnv(getDefaultIngestionConsumerConfig())
    initSuperProperties(PLUGIN_SERVER_EVENTS_INGESTION_PIPELINE)

    await new ServerClass().start()
}

void main()
