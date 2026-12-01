import { processEvent } from '.'

import { LegacyTransformationPlugin } from '../../types'

export const pluginStonlyCleanCampaignName: LegacyTransformationPlugin = {
    processEvent,
    template: {
        free: true,
        status: 'deprecated',
        type: 'transformation',
        id: 'plugin-Plugin-Stonly-Clean-Campaign-Name',
        name: 'Clean Campaign Name',
        description: 'Clean campaign name',
        icon_url: 'https://res.cloudinary.com/dmukukwp6/image/upload/q_auto,f_auto/builder_hog_01_955c082cad.png',
        category: ['Custom'],
        code_language: 'javascript',
        code: `return event`,
        inputs_schema: [],
    },
}
