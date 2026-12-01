import type { UtmTagKey, UtmTagValues } from './UtmTagFields'

export interface UtmTagPreview {
    defaults: Record<UtmTagKey, string>
    example: string
    hasVariables: boolean
}

export function getUtmTagPreview(value: UtmTagValues, campaignDefault: string, contentDefault: string): UtmTagPreview {
    const defaults: Record<UtmTagKey, string> = {
        utm_source: 'posthog',
        utm_medium: 'email',
        utm_campaign: campaignDefault,
        utm_content: contentDefault,
    }
    const values = (Object.keys(defaults) as UtmTagKey[])
        .map((key) => [key, (value[key] || defaults[key]).trim()] as const)
        .filter(([, tagValue]) => tagValue)
    const example = values
        .map(([key, tagValue]) => `${key}=${tagValue.includes('{{') ? tagValue : encodeURIComponent(tagValue)}`)
        .join('&')
    const hasVariables = values.some(([, tagValue]) => tagValue.includes('{{'))

    return { defaults, example, hasVariables }
}

export function setUtmTagValue(value: UtmTagValues, key: UtmTagKey, next: string): UtmTagValues {
    const { [key]: _, ...rest } = value
    return next.trim() ? { ...rest, [key]: next } : rest
}
