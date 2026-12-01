import { ProcessedPluginEvent } from '~/plugin-scaffold'

import { LegacyDestinationPluginMeta } from '../../types'

export type EngagePluginEvent = ProcessedPluginEvent & {
    config?: any
}

export const onEvent = async (
    _event: EngagePluginEvent,
    { config, fetch }: LegacyDestinationPluginMeta
): Promise<void> => {
    const event = _event.event
    if (event.startsWith('$')) {
        if (!['$identify', '$groupidentify', '$set', '$unset', '$create_alias'].includes(event)) {
            return
        }
    }
    if (event.startsWith('plugin')) {
        return
    }

    const auth = 'Basic ' + Buffer.from(`${config.publicKey}:${config.secret}`).toString('base64')
    delete config.publicKey
    delete config.secret
    _event.config = config

    await fetch('https://api.engage.so/posthog', {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
            Authorization: auth,
        },
        body: JSON.stringify(_event),
    })
}
