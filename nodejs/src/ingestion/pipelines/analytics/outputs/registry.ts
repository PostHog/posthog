import { EVENTS_OUTPUT, FLAG_EVALUATIONS_OUTPUT, REALTIME_ONLY_EVENTS_OUTPUT } from '.'

import {
    APP_METRICS_OUTPUT,
    DLQ_OUTPUT,
    GROUPS_OUTPUT,
    HEATMAPS_INGESTION_OUTPUT,
    INGESTION_WARNINGS_OUTPUT,
    LOG_ENTRIES_OUTPUT,
    OVERFLOW_OUTPUT,
    TOPHOG_OUTPUT,
} from '~/common/outputs'
import { IngestionOutputsBuilder } from '~/common/outputs/ingestion-outputs-builder'

/** Register all analytics ingestion outputs on the builder. Call `.build(registry, config)` to resolve. */
export function createOutputsRegistry() {
    return new IngestionOutputsBuilder()
        .register(EVENTS_OUTPUT, {
            topicKey: 'INGESTION_OUTPUT_EVENTS_TOPIC',
            producerKey: 'INGESTION_OUTPUT_EVENTS_PRODUCER',
        })
        .register(FLAG_EVALUATIONS_OUTPUT, {
            topicKey: 'INGESTION_OUTPUT_FLAG_EVALUATIONS_TOPIC',
            producerKey: 'INGESTION_OUTPUT_FLAG_EVALUATIONS_PRODUCER',
        })
        .register(REALTIME_ONLY_EVENTS_OUTPUT, {
            topicKey: 'INGESTION_OUTPUT_REALTIME_ONLY_EVENTS_TOPIC',
            producerKey: 'INGESTION_OUTPUT_REALTIME_ONLY_EVENTS_PRODUCER',
        })
        .register(INGESTION_WARNINGS_OUTPUT, {
            topicKey: 'INGESTION_OUTPUT_INGESTION_WARNINGS_TOPIC',
            producerKey: 'INGESTION_OUTPUT_INGESTION_WARNINGS_PRODUCER',
        })
        .register(DLQ_OUTPUT, {
            topicKey: 'INGESTION_OUTPUT_DLQ_TOPIC',
            producerKey: 'INGESTION_OUTPUT_DLQ_PRODUCER',
        })
        .register(OVERFLOW_OUTPUT, {
            topicKey: 'INGESTION_OUTPUT_OVERFLOW_TOPIC',
            producerKey: 'INGESTION_OUTPUT_OVERFLOW_PRODUCER',
        })
        .register(HEATMAPS_INGESTION_OUTPUT, {
            topicKey: 'INGESTION_OUTPUT_HEATMAPS_INGESTION_TOPIC',
            producerKey: 'INGESTION_OUTPUT_HEATMAPS_INGESTION_PRODUCER',
        })
        .register(GROUPS_OUTPUT, {
            topicKey: 'INGESTION_OUTPUT_GROUPS_TOPIC',
            producerKey: 'INGESTION_OUTPUT_GROUPS_PRODUCER',
        })
        .register(APP_METRICS_OUTPUT, {
            topicKey: 'INGESTION_OUTPUT_APP_METRICS_TOPIC',
            producerKey: 'INGESTION_OUTPUT_APP_METRICS_PRODUCER',
        })
        .register(LOG_ENTRIES_OUTPUT, {
            topicKey: 'INGESTION_OUTPUT_LOG_ENTRIES_TOPIC',
            producerKey: 'INGESTION_OUTPUT_LOG_ENTRIES_PRODUCER',
        })
        .register(TOPHOG_OUTPUT, {
            topicKey: 'INGESTION_OUTPUT_TOPHOG_TOPIC',
            producerKey: 'INGESTION_OUTPUT_TOPHOG_PRODUCER',
        })
}
