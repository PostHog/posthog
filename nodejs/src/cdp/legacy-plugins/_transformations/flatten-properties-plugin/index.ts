import { PluginEvent } from '~/plugin-scaffold'

import { LegacyTransformationPluginMeta } from '../../types'

const eventDenyList = ['$autocapture', 'organization usage report']

export function processEvent(event: PluginEvent, { config }: LegacyTransformationPluginMeta) {
    try {
        if (!eventDenyList.includes(event.event) && event.properties) {
            event.properties = flattenProperties(event.properties, config.separator)
        }
    } catch (e) {
        throw e
    }
    return event
}

const propertyDenyList = [
    '$elements',
    '$elements_chain',
    '$groups',
    '$active_feature_flags',
    '$heatmap_data',
    '$web_vitals_data',
]

const isWebVitalsEventObject = (key: string): boolean => key.startsWith('$web_vitals_') && key.endsWith('_event')

const flattenProperties = (props: Record<string, any>, sep: string, nestedChain: string[] = []) => {
    const newProps: Record<string, any> = {}
    for (const [key, value] of Object.entries(props)) {
        if (propertyDenyList.includes(key) || isWebVitalsEventObject(key)) {
        } else if (key === '$set' || key === '$set_once' || key === '$group_set') {
            newProps[key] = { ...props[key], ...flattenProperties(props[key], sep) }
        } else if (Array.isArray(value)) {
            Object.assign(newProps, flattenProperties(props[key], sep, [...nestedChain, key]))
        } else if (value !== null && typeof value === 'object' && Object.keys(value).length > 0) {
            Object.assign(newProps, flattenProperties(props[key], sep, [...nestedChain, key]))
        } else {
            if (nestedChain.length > 0) {
                newProps[nestedChain.join(sep) + `${sep}${key}`] = value
            }
        }
    }
    if (nestedChain.length > 0) {
        return newProps
    }
    return { ...props, ...newProps }
}
