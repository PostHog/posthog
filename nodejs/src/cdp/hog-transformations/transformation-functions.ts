import { detect } from 'detect-browser'

import { GeoIp } from '~/common/utils/geoip'

import { KNOWN_BOT_IP_LIST, KNOWN_BOT_UA_LIST } from './bots/bots'

const MAX_DEPTH = 3

function cleanNullValuesInternal(value: unknown, depth: number): unknown {
    if (depth > MAX_DEPTH) {
        return value
    }

    if (value === null) {
        return null
    }

    if (Array.isArray(value)) {
        return value.map((item) => cleanNullValuesInternal(item, depth + 1)).filter((item) => item !== null)
    }

    if (typeof value === 'object' && value !== null) {
        const result: Record<string, any> = {}
        for (const [key, val] of Object.entries(value)) {
            const cleaned = cleanNullValuesInternal(val, depth + 1)
            if (cleaned !== null) {
                result[key] = cleaned
            }
        }
        return result
    }

    return value
}

export function cleanNullValues(value: unknown): unknown {
    return cleanNullValuesInternal(value, 1)
}

export const isKnownBotUserAgent = (value: unknown): boolean => {
    if (typeof value !== 'string') {
        return false
    }

    const userAgent = (value as string).toLowerCase()
    return KNOWN_BOT_UA_LIST.some((bot) => userAgent.includes(bot))
}

export const isKnownBotIp = (ip: unknown): boolean => {
    if (typeof ip !== 'string') {
        return false
    }

    const ipString = ip as string
    return KNOWN_BOT_IP_LIST.includes(ipString)
}

const detectDevice = (userAgent: string): string => {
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
    }
    return ''
}

const detectDeviceType = (userAgent: string): string => {
    const device = detectDevice(userAgent)
    if (device === 'iPad' || device === 'Android Tablet') {
        return 'Tablet'
    } else if (device) {
        return 'Mobile'
    }
    return 'Desktop'
}

export const MAX_USER_AGENT_LENGTH = 1024

export const parseUserAgent = (
    value: unknown
): {
    browser: string | null
    browserVersion: string | null
    os: string | null
    browserType: string | null
    device: string
    deviceType: string
} | null => {
    if (typeof value !== 'string' || value === '' || value.length > MAX_USER_AGENT_LENGTH) {
        return null
    }

    const agentInfo = detect(value)
    return {
        browser: agentInfo ? agentInfo.name : null,
        browserVersion: agentInfo ? agentInfo.version : null,
        os: agentInfo && 'os' in agentInfo ? agentInfo.os : null,
        browserType: agentInfo ? agentInfo.type : null,
        device: detectDevice(value),
        deviceType: detectDeviceType(value),
    }
}

const FLATTEN_PROPERTY_DENYLIST = [
    '$elements',
    '$elements_chain',
    '$groups',
    '$active_feature_flags',
    '$heatmap_data',
    '$web_vitals_data',
]

const isWebVitalsEventObject = (key: string): boolean => key.startsWith('$web_vitals_') && key.endsWith('_event')

const MAX_SEPARATOR_LENGTH = 100
const MAX_FLATTENED_KEYS = 100000
const MAX_FLATTENED_KEY_BYTES = 5_000_000

function flattenPropertiesInternal(
    props: Record<string, any>,
    sep: string,
    nestedChain: string[],
    budget: { keys: number; bytes: number }
): Record<string, any> {
    const newProps: Record<string, any> = {}
    for (const [key, value] of Object.entries(props)) {
        if (budget.keys <= 0 || budget.bytes <= 0) {
            break
        }
        if (FLATTEN_PROPERTY_DENYLIST.includes(key) || isWebVitalsEventObject(key)) {
        } else if (key === '$set' || key === '$set_once' || key === '$group_set') {
            newProps[key] = { ...(props[key] as object), ...flattenPropertiesInternal(props[key], sep, [], budget) }
        } else if (
            Array.isArray(value) ||
            (value !== null && typeof value === 'object' && Object.keys(value).length > 0)
        ) {
            Object.assign(newProps, flattenPropertiesInternal(props[key], sep, [...nestedChain, key], budget))
        } else if (nestedChain.length > 0) {
            const flatKey = nestedChain.join(sep) + sep + key
            newProps[flatKey] = value
            budget.keys -= 1
            budget.bytes -= flatKey.length
        }
    }
    return nestedChain.length > 0 ? newProps : { ...props, ...newProps }
}

export const flattenProperties = (properties: unknown, separator?: unknown): unknown => {
    if (properties === null || typeof properties !== 'object' || Array.isArray(properties)) {
        return properties
    }
    let sep = typeof separator === 'string' && separator.length > 0 ? separator : '__'
    if (sep.length > MAX_SEPARATOR_LENGTH) {
        sep = '__'
    }
    return flattenPropertiesInternal(properties as Record<string, any>, sep, [], {
        keys: MAX_FLATTENED_KEYS,
        bytes: MAX_FLATTENED_KEY_BYTES,
    })
}

export const getTransformationFunctions = (geoipLookup: GeoIp) => {
    return {
        geoipLookup: (val: unknown): any => {
            return typeof val === 'string' ? geoipLookup.city(val) : null
        },
        cleanNullValues,
        isKnownBotUserAgent,
        isKnownBotIp,
        parseUserAgent,
        flattenProperties,
        postHogCapture: () => {
            throw new Error('posthogCapture is not supported in transformations')
        },
    }
}
