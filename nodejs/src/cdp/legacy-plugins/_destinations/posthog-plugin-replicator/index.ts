import { ProcessedPluginEvent, RetryError } from '~/plugin-scaffold'

import { LegacyDestinationPluginMeta } from '../../types'

export interface ReplicatorMetaInput {
    config: {
        host: string
        project_api_key: string
        replication: string
        events_to_ignore: string
        disable_geoip: 'Yes' | 'No'
    }
}

type StrippedEvent = Omit<ProcessedPluginEvent, 'team_id' | 'ip' | 'person'>

const reverseAutocaptureEvent = (autocaptureEvent: StrippedEvent) => {
    const { elements, properties, ...event } = autocaptureEvent

    const $elements = elements?.map((el) => {
        const { attributes, text, ...commonProps } = el
        return {
            ...commonProps,
            $el_text: text,
            ...attributes,
        }
    })

    return {
        ...event,
        properties: $elements
            ? {
                  ...properties,
                  $elements,
              }
            : properties,
    }
}

export const onEvent = async (
    event: ProcessedPluginEvent,
    { config, fetch, logger }: LegacyDestinationPluginMeta
): Promise<void> => {
    const replication = parseInt(config.replication) || 1
    if (replication > 1) {
        throw Error('Replication factor > 1 is not allowed')
    }

    const eventsToIgnore = new Set(
        config.events_to_ignore && config.events_to_ignore.trim() !== ''
            ? config.events_to_ignore.split(',').map((event: string) => event.trim())
            : null
    )
    if (eventsToIgnore.has(event.event)) {
        return
    }

    const { team_id, ...sendableEvent } = { ...event, token: config.project_api_key }

    if (config.disable_geoip === 'Yes') {
        sendableEvent.properties.$geoip_disable = true
    }

    const finalSendableEvent =
        sendableEvent.event === '$autocapture' ? reverseAutocaptureEvent(sendableEvent) : sendableEvent

    const batch = []
    for (let i = 0; i < replication; i++) {
        batch.push(finalSendableEvent)
    }

    if (batch.length > 0) {
        const batchDescription = `${batch.length} event${batch.length > 1 ? 's' : ''}`

        await fetch(`https://${config.host.replace(/\/$/, '')}/e`, {
            method: 'POST',
            body: JSON.stringify(batch),
            headers: { 'Content-Type': 'application/json' },
        }).then(
            (res) => {
                if (res.status >= 200 && res.status < 300) {
                    logger.log(`Flushed ${batchDescription} to ${config.host}`)
                } else if (res.status >= 500) {
                    logger.error(
                        `Failed to submit ${batchDescription} to ${config.host} due to server error: ${res.status}`
                    )
                    throw new RetryError(`Server error: ${res.status}`)
                } else {
                    logger.warn(`Skipping ${batchDescription}, rejected by ${config.host}: ${res.status}`)
                }
            },
            (err) => {
                if (err.name === 'AbortError' || err.name === 'FetchError') {
                    logger.error(`Failed to submit ${batchDescription} to ${config.host} due to network error`, err)
                    throw new RetryError(`Target is unreachable: ${(err as Error).message}`)
                }
                logger.error(`Failed to submit ${batchDescription} to ${config.host} due to unexpected error`, err)
                throw err
            }
        )
    }
}
