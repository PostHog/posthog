import { CommonConfig } from '~/common/config'

import { InternalCaptureV1Client, disableGeoipWithoutClientIp } from './internal-capture-v1'

export { disableGeoipWithoutClientIp }

export type InternalCaptureEvent = {
    team_id: number
    team_token: string
    event: string
    distinct_id: string
    properties?: Record<string, any>
    timestamp?: string
}

export type InternalCaptureConfig = Pick<CommonConfig, 'CAPTURE_INTERNAL_URL' | 'CAPTURE_AI_INTERNAL_URL'>

export class InternalCaptureService {
    private v1Client: InternalCaptureV1Client

    constructor(config: InternalCaptureConfig) {
        this.v1Client = new InternalCaptureV1Client(config.CAPTURE_INTERNAL_URL, config.CAPTURE_AI_INTERNAL_URL)
    }

    /** Never rejects: every outcome is counted and logged by the v1 client. */
    async capture(event: InternalCaptureEvent): Promise<void> {
        await this.v1Client.capture(event)
    }
}
