import { instrumentFn } from '~/common/tracing/tracing-utils'

import { CyclotronJobInvocationResult } from '../types'
import { CapturedEventsService } from './captured-events/captured-events.service'
import { ConversionWatchersService } from './conversion-watchers/conversion-watchers.service'
import { EmailStatusService } from './messaging/email-status.service'
import { MessageAssetsService } from './messaging/message-assets.service'
import { HogFunctionMonitoringService } from './monitoring/hog-function-monitoring.service'
import { HogInvocationResultsService } from './monitoring/hog-invocation-results.service'
import { WarehouseWebhooksService } from './warehouse/warehouse-webhooks.service'

export interface ResultSink {
    flush(): Promise<void>
    stop(): Promise<void>
}

export class InvocationResultsService {
    private readonly sinks: ResultSink[]

    constructor(
        public readonly monitoringService: HogFunctionMonitoringService,
        public readonly invocationResultsRowsService: HogInvocationResultsService,
        public readonly warehouseWebhooksService: WarehouseWebhooksService,
        public readonly capturedEventsService: CapturedEventsService,
        public readonly messageAssetsService: MessageAssetsService,
        public readonly conversionWatchersService: ConversionWatchersService,
        public readonly emailStatusService: EmailStatusService
    ) {
        this.sinks = [
            monitoringService,
            invocationResultsRowsService,
            warehouseWebhooksService,
            capturedEventsService,
            messageAssetsService,
            conversionWatchersService,
            emailStatusService,
        ]
    }

    queueInvocationResults(results: CyclotronJobInvocationResult[]): Promise<void> {
        return instrumentFn(`cdpConsumer.handleEachBatch.produceResults`, async () => {
            this.monitoringService.queueInvocationResults(results)
            this.invocationResultsRowsService.queueInvocationResults(results)
            this.warehouseWebhooksService.queueInvocationResults(results)
            this.messageAssetsService.queueInvocationResults(results)
            this.conversionWatchersService.queueInvocationResults(results)
            this.emailStatusService.queueInvocationResults(results)
            await this.capturedEventsService.queueInvocationResults(results)
        })
    }

    async flush(): Promise<void> {
        await Promise.all(this.sinks.map((sink) => sink.flush()))
    }

    async queueInvocationResultsAndFlush(results: CyclotronJobInvocationResult[]): Promise<void> {
        await this.queueInvocationResults(results)
        await this.flush()
    }

    async stop(): Promise<void> {
        await Promise.all(this.sinks.map((sink) => sink.stop()))
    }
}
