import { Gauge } from 'prom-client'

import { IngestionOutputs } from '~/common/outputs/ingestion-outputs'
import { logger } from '~/common/utils/logger'
import { captureException } from '~/common/utils/posthog'

import { WAREHOUSE_SOURCE_WEBHOOKS_OUTPUT, WarehouseSourceWebhooksOutput } from '../../outputs/outputs'
import { CyclotronJobInvocationResult, WarehouseWebhookPayload } from '../../types'

const warehouseWebhookPendingPayloads = new Gauge({
    name: 'cdp_warehouse_webhook_pending_payloads',
    help: 'Number of warehouse webhook payloads queued and waiting to be flushed to Kafka.',
})

export class WarehouseWebhooksService {
    private queuedPayloads: WarehouseWebhookPayload[] = []

    constructor(private outputs: IngestionOutputs<WarehouseSourceWebhooksOutput>) {}

    queue(payloads: WarehouseWebhookPayload[]): void {
        if (payloads.length === 0) {
            return
        }
        for (const payload of payloads) {
            this.queuedPayloads.push(payload)
        }
        warehouseWebhookPendingPayloads.set(this.queuedPayloads.length)
    }

    queueInvocationResults(results: CyclotronJobInvocationResult[]): void {
        for (const result of results) {
            if (result.warehouseWebhookPayloads && result.warehouseWebhookPayloads.length > 0) {
                this.queue(result.warehouseWebhookPayloads)
            }
        }
    }

    async stop(): Promise<void> {
        return Promise.resolve()
    }

    async flush(): Promise<void> {
        const payloads = this.queuedPayloads
        this.queuedPayloads = []
        warehouseWebhookPendingPayloads.set(0)

        if (payloads.length === 0) {
            return
        }

        await Promise.all(
            payloads.map((payload) =>
                this.outputs
                    .produce(WAREHOUSE_SOURCE_WEBHOOKS_OUTPUT, {
                        key: Buffer.from(`${payload.team_id}:${payload.schema_id}`),
                        value: Buffer.from(
                            JSON.stringify({
                                schema_id: payload.schema_id,
                                team_id: payload.team_id,
                                payload: JSON.stringify(payload.payload),
                            })
                        ),
                    })
                    .catch((error) => {
                        logger.error('Error producing warehouse webhook payload', { error })
                        captureException(error)
                    })
            )
        )
    }
}
