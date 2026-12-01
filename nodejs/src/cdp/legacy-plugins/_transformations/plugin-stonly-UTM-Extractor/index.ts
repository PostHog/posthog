import { URL } from 'url'

import { PluginEvent } from '~/plugin-scaffold'

import { LegacyTransformationPluginMeta } from '../../types'

const extractUtmFromUrl = (urlString: string, utm: string) => {
    const url = new URL(urlString)
    return url.searchParams.get(utm)
}

const utmProperties = ['utm_source', 'utm_medium', 'utm_campaign', 'utm_content', 'utm_term']

const urlProperties = ['current_url', '$current_url', 'signUpPageConversion', 'signUpPageLanding', 'firstPageViewed']

export function processEvent(event: PluginEvent, _: LegacyTransformationPluginMeta) {
    let didAddUtms = false
    if (event.properties) {
        for (const urlProp of urlProperties) {
            if (event.properties[urlProp] !== undefined && event.properties[urlProp].includes('utm')) {
                for (const utmProp of utmProperties) {
                    if (!event.properties[utmProp]) {
                        const extractedUtm = extractUtmFromUrl(event.properties[urlProp], utmProp)
                        if (extractedUtm) {
                            event.properties[utmProp] = extractedUtm
                            didAddUtms = true
                        }
                    }
                }
            }
            if (didAddUtms) {
                return event
            }
        }
    }
    return event
}
