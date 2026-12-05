import { FEATURE_FLAGS } from 'lib/constants'

import { FeaturePreviewGateConfig } from '~/types'

import { AI_VISIBILITY_STAGE } from './aiVisibilityStage'

export const aiVisibilityFeaturePreviewGate: FeaturePreviewGateConfig = {
    flag: FEATURE_FLAGS.WEB_ANALYTICS_CONTENT_AUTOPILOT,
    title: 'Try AI visibility',
    description: `See how AI engines such as ChatGPT and Claude answer the questions your buyers ask, and whether they name or cite your site. AI visibility is in ${AI_VISIBILITY_STAGE}. Request access below and our team will set you up.`,
    docsURL: 'https://posthog.com/docs/web-analytics/ai-visibility',
    offerRequestAccess: true,
}
