import type { Meta, StoryFn } from '@storybook/react'

import { FEATURE_FLAGS } from 'lib/constants'

import { mswDecorator } from '~/mocks/browser'

import type { AEOEngineSettingApi } from 'products/web_analytics/frontend/generated/api.schemas'

import { AiVisibilityEnginesSetting } from './AiVisibilityEnginesSetting'
import { EXAMPLE_ENGINE_SETTINGS } from './contentAutopilotStoryFixtures'

const PROVIDER_NOTICE = 'This engine sends the full text of each checked prompt to a third-party data provider.'

const ENGINES: AEOEngineSettingApi[] = [
    ...EXAMPLE_ENGINE_SETTINGS,
    ...[
        'gemini-google-search',
        'perplexity-api',
        'chatgpt-app',
        'gemini-app',
        'google-ai-mode',
        'google-ai-overview',
    ].map(
        (engine): AEOEngineSettingApi => ({
            engine,
            notice: engine === 'gemini-google-search' ? null : PROVIDER_NOTICE,
            mode: 'web_search',
            available: true,
            enabled: engine !== 'google-ai-overview',
            frequency: 'weekly',
        })
    ),
    {
        engine: 'gemini-no-search',
        notice: null,
        mode: 'no_search',
        available: true,
        enabled: false,
        frequency: 'weekly',
    },
]

const meta: Meta<typeof AiVisibilityEnginesSetting> = {
    title: 'Products/Web Analytics/Content autopilot/Engines setting',
    component: AiVisibilityEnginesSetting,
    parameters: {
        featureFlags: [FEATURE_FLAGS.WEB_ANALYTICS_CONTENT_AUTOPILOT],
        testOptions: { snapshotBrowsers: [] },
    },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/aeo_engines/': () => [200, ENGINES],
            },
        }),
    ],
}

export default meta

export const Engines: StoryFn<typeof AiVisibilityEnginesSetting> = () => (
    <div className="p-4 max-w-200" data-quill>
        <AiVisibilityEnginesSetting />
    </div>
)
