import { detect } from 'detect-browser'

import { PluginEvent } from '~/plugin-scaffold'

import { LegacyTransformationPluginMeta } from '../../types'

export type UserAgentMeta = LegacyTransformationPluginMeta & {
    config: {
        enable: string
        enableSegmentAnalyticsJs?: string
        overrideUserAgentDetails?: string
        debugMode?: string
    }
    global: {
        enabledPlugin: boolean
        enableSegmentAnalyticsJs: boolean
        overrideUserAgentDetails: boolean
        debugMode: boolean
    }
}

export function setupPlugin({ config, global }: UserAgentMeta) {
    try {
        global.enableSegmentAnalyticsJs = config.enableSegmentAnalyticsJs === 'true'
        global.overrideUserAgentDetails = config.overrideUserAgentDetails === 'true'
        global.debugMode = config.debugMode === 'true'
    } catch {
        throw new Error('Failed to read the configuration')
    }
}

export function processEvent(event: PluginEvent, { global, logger }: UserAgentMeta) {
    const properties = event.properties || {}
    const availableKeysOfEvent = Object.keys(properties)

    let userAgent = ''

    if (global.enableSegmentAnalyticsJs) {
        const hasSegmentUserAgentKey = availableKeysOfEvent.includes('segment_userAgent')
        if (!hasSegmentUserAgentKey) {
            if (global.debugMode) {
                logger.warn(`UserAgentPlugin.processEvent(): Event is missing segment_userAgent`)
            }

            return event
        }

        userAgent = `${properties.segment_userAgent ?? ''}`
    } else {
        const hasUserAgentKey =
            availableKeysOfEvent.includes('$user-agent') ||
            availableKeysOfEvent.includes('$useragent') ||
            availableKeysOfEvent.includes('$user_agent')
        if (!hasUserAgentKey) {
            if (global.debugMode) {
                logger.warn(`UserAgentPlugin.processEvent(): Event is missing $useragent or $user-agent`)
            }

            return event
        }

        if (properties.$useragent) {
            userAgent = properties.$useragent
        } else if (properties['$user-agent']) {
            userAgent = properties['$user-agent']
        } else if (properties.$user_agent) {
            userAgent = properties.$user_agent
        }

        delete properties.$useragent
        delete properties['$user-agent']
        delete properties.$user_agent
    }

    if (!userAgent || userAgent === '') {
        if (global.debugMode) {
            logger.warn(`UserAgentPlugin.processEvent(): $useragent is empty`)
        }

        return event
    }

    const agentInfo = detect(userAgent)
    const device = detectDevice(userAgent)
    const deviceType = detectDeviceType(userAgent)

    const eventProperties = Object.keys(properties)
    const hasBrowserProperties = eventProperties.some((value: string) =>
        ['$browser', '$browser_version', '$os', '$device', '$device_type'].includes(value)
    )

    if (!global.overrideUserAgentDetails && hasBrowserProperties) {
        if (global.debugMode) {
            logger.warn(
                `UserAgentPlugin.processEvent(): The event has $browser, $browser_version, $os, $device, or $device_type but the option 'overrideUserAgentDetails' is not enabled.`
            )
        }

        return event
    }

    properties['$device'] = device
    properties['$device_type'] = deviceType

    if (agentInfo) {
        properties['$browser'] = agentInfo.name
        properties['$browser_version'] = agentInfo.version
        properties['$os'] = agentInfo.os
        properties['$browser_type'] = agentInfo.type
    }

    event.properties = properties

    return event
}

function detectDevice(userAgent: string) {
    if (/Windows Phone/i.test(userAgent) || /WPDesktop/.test(userAgent)) {
        return 'Windows Phone'
    } else if (/iPad/.test(userAgent)) {
        return 'iPad'
    } else if (/iPod/.test(userAgent)) {
        return 'iPod Touch'
    } else if (/iPhone/.test(userAgent)) {
        return 'iPhone'
    } else if (/(BlackBerry|PlayBook|BB10)/i.test(userAgent)) {
        return 'BlackBerry'
    } else if (/Android/.test(userAgent) && !/Mobile/.test(userAgent)) {
        return 'Android Tablet'
    } else if (/Android/.test(userAgent)) {
        return 'Android'
    } else {
        return ''
    }
}

function detectDeviceType(userAgent: string) {
    const device = detectDevice(userAgent)
    if (device === 'iPad' || device === 'Android Tablet') {
        return 'Tablet'
    } else if (device) {
        return 'Mobile'
    } else {
        return 'Desktop'
    }
}
