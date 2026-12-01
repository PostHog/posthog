import { processEvent } from '.'

import { LegacyTransformationPlugin } from '../../types'

export const posthogPluginGeoip: LegacyTransformationPlugin = {
    processEvent,
    template: {
        free: true,
        status: 'hidden',
        type: 'transformation',
        id: 'plugin-posthog-plugin-geoip',
        name: 'GeoIP',
        description: 'Enrich events with GeoIP data',
        icon_url: '/static/transformations/geoip.png',
        category: ['Custom'],
        code_language: 'javascript',
        code: `return event`,
        inputs_schema: [],
    },
}
