import { URLSearchParams } from 'url'

import { PluginEvent } from '~/plugin-scaffold'

import { LegacyTransformationPluginMeta } from '../../types'

export function processEvent(event: PluginEvent, { logger }: LegacyTransformationPluginMeta) {
    try {
        if (event.properties && event.properties.$current_url) {
            const url = new URL(event.properties.$current_url)
            const params = new URLSearchParams(url.searchParams)
            for (const [key, val] of params.entries()) {
                event.properties[`url_${key}`] = val
            }
        }
    } catch (e) {
        logger.error('Error parsing URL', e)
    }
    return event
}
