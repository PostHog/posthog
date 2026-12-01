import { createHash } from 'crypto'

import { PluginEvent } from '~/plugin-scaffold'

import { LegacyTransformationPluginMeta } from '../../types'

export function setupPlugin({ config, global }: LegacyTransformationPluginMeta) {
    const percentage = parseFloat(config.percentage)
    if (isNaN(percentage) || percentage > 100 || percentage < 0) {
        throw new Error('Percentage must be a number between 0 and 100.')
    }
    global.percentage = percentage
    global.randomSampling = config.samplingMethod === 'Random sampling'
    global.triggeringEvents =
        (config.triggeringEvents ?? '').trim() === ''
            ? []
            : config.triggeringEvents.split(',').map((event: string) => event.trim())
}

export function processEvent(event: PluginEvent, { global }: LegacyTransformationPluginMeta) {
    let shouldIngestEvent = true
    if (global.triggeringEvents.length === 0 || global.triggeringEvents.includes(event.event)) {
        if (global.randomSampling) {
            shouldIngestEvent = Math.round(Math.random() * 100) <= global.percentage
        } else {
            const hash = createHash('sha256').update(event.distinct_id).digest('hex')
            const decisionValue = parseInt(hash.substring(0, 15), 16) / 0xfffffffffffffff
            shouldIngestEvent = decisionValue <= global.percentage / 100
        }
    }

    if (shouldIngestEvent) {
        return event
    }
    return null
}
