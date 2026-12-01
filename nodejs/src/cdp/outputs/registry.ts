import {
    APP_METRICS_OUTPUT,
    HOG_INVOCATION_RESULTS_OUTPUT,
    LOG_ENTRIES_OUTPUT,
    MESSAGE_ASSETS_OUTPUT,
} from '~/common/outputs'
import { IngestionOutputsBuilder } from '~/common/outputs/ingestion-outputs-builder'

import {
    CDP_EVENTS_DLQ_OUTPUT,
    CDP_INTAKE_DLQ_OUTPUT,
    CDP_INTAKE_MSK_TRANSACTIONAL_EMAIL_OUTPUT,
    CDP_INTAKE_MSK_WORKFLOW_WEBHOOK_OUTPUT,
    EMAIL_STATUS_OUTPUT,
    SES_WEBHOOKS_OUTPUT,
    WAREHOUSE_SOURCE_WEBHOOKS_OUTPUT,
} from './outputs'

export function createCdpOutputsRegistry() {
    return new IngestionOutputsBuilder()
        .register(APP_METRICS_OUTPUT, {
            topicKey: 'HOG_FUNCTION_MONITORING_APP_METRICS_TOPIC',
            producerKey: 'HOG_FUNCTION_MONITORING_APP_METRICS_PRODUCER',
        })
        .register(LOG_ENTRIES_OUTPUT, {
            topicKey: 'HOG_FUNCTION_MONITORING_LOG_ENTRIES_TOPIC',
            producerKey: 'HOG_FUNCTION_MONITORING_LOG_ENTRIES_PRODUCER',
        })
        .register(HOG_INVOCATION_RESULTS_OUTPUT, {
            topicKey: 'HOG_INVOCATION_RESULTS_TOPIC',
            producerKey: 'HOG_INVOCATION_RESULTS_PRODUCER',
        })
        .register(MESSAGE_ASSETS_OUTPUT, {
            topicKey: 'MESSAGE_ASSETS_TOPIC',
            producerKey: 'MESSAGE_ASSETS_PRODUCER',
        })
        .register(WAREHOUSE_SOURCE_WEBHOOKS_OUTPUT, {
            topicKey: 'CDP_WAREHOUSE_SOURCE_WEBHOOKS_TOPIC',
            producerKey: 'CDP_WAREHOUSE_SOURCE_WEBHOOKS_PRODUCER',
        })
        .register(CDP_EVENTS_DLQ_OUTPUT, {
            topicKey: 'CDP_EVENTS_DLQ_TOPIC',
            producerKey: 'CDP_EVENTS_DLQ_PRODUCER',
        })
        .register(CDP_INTAKE_DLQ_OUTPUT, {
            topicKey: 'CDP_INTAKE_DLQ_TOPIC',
            producerKey: 'CDP_INTAKE_DLQ_PRODUCER',
        })
        .register(CDP_INTAKE_MSK_TRANSACTIONAL_EMAIL_OUTPUT, {
            topicKey: 'CDP_INTAKE_TRANSACTIONAL_EMAIL_TOPIC',
            producerKey: 'CDP_INTAKE_MSK_PRODUCER',
        })
        .register(CDP_INTAKE_MSK_WORKFLOW_WEBHOOK_OUTPUT, {
            topicKey: 'CDP_INTAKE_WORKFLOW_WEBHOOK_TOPIC',
            producerKey: 'CDP_INTAKE_MSK_PRODUCER',
        })
        .register(SES_WEBHOOKS_OUTPUT, {
            topicKey: 'CDP_SES_WEBHOOKS_TOPIC',
            producerKey: 'CDP_SES_WEBHOOKS_PRODUCER',
        })
        .register(EMAIL_STATUS_OUTPUT, {
            topicKey: 'EMAIL_STATUS_TOPIC',
            producerKey: 'EMAIL_STATUS_PRODUCER',
        })
}
