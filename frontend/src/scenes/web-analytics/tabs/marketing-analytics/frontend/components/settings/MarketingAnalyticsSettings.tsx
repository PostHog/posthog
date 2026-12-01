import { LemonCollapse } from '@posthog/lemon-ui'

import { BaseCurrency } from 'lib/components/BaseCurrency/BaseCurrency'
import { FlaggedFeature } from 'lib/components/FlaggedFeature'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { sceneConfigurations } from 'scenes/scenes'
import { Scene } from 'scenes/sceneTypes'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneDivider } from '~/layout/scenes/components/SceneDivider'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'

import { LegacyOAuthReconnectBanner } from '../LegacyOAuthReconnectBanner'
import { AttributionSettings } from './AttributionSettings'
import { BrandNamesSettings } from './BrandNamesSettings'
import { ConversionGoalsConfiguration } from './ConversionGoalsConfiguration'
import { ExternalDataSourceConfiguration } from './ExternalDataSourceConfiguration'
import { MarketingIntegrationAdvancedSettings } from './MarketingIntegrationAdvancedSettings'
import { QuillMarketingAnalyticsSettings } from './QuillMarketingAnalyticsSettings'
import { TargetCpaSettings } from './TargetCpaSettings'

export function MarketingAnalyticsSettings({
    hideTitle = false,
    hideBaseCurrency = false,
}: {
    hideTitle?: boolean
    hideBaseCurrency?: boolean
}): JSX.Element {
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')

    if (todayRailNav) {
        return <QuillMarketingAnalyticsSettings hideBaseCurrency={hideBaseCurrency} />
    }

    return (
        <SceneContent>
            {!hideTitle && (
                <SceneTitleSection
                    name={sceneConfigurations[Scene.MarketingAnalyticsSettings].name}
                    description={sceneConfigurations[Scene.MarketingAnalyticsSettings].description}
                    resourceType={{
                        type: sceneConfigurations[Scene.MarketingAnalyticsSettings].iconType || 'default_icon_type',
                    }}
                />
            )}
            <LegacyOAuthReconnectBanner />
            <ExternalDataSourceConfiguration />
            <SceneDivider />
            <ConversionGoalsConfiguration />
            <SceneDivider />
            <AttributionSettings />
            <FlaggedFeature flag="marketing-analytics-recommendations">
                <>
                    <SceneDivider />
                    <BrandNamesSettings />
                    <TargetCpaSettings />
                </>
            </FlaggedFeature>
            <SceneDivider />
            {!hideBaseCurrency && (
                <>
                    <SceneDivider />
                    <BaseCurrency />
                </>
            )}
            <FlaggedFeature flag="advance-marketing-analytics-settings">
                <>
                    <SceneDivider />
                    <LemonCollapse
                        panels={[
                            {
                                key: 'advanced-marketing-settings',
                                header: 'Advanced marketing settings',
                                content: <MarketingIntegrationAdvancedSettings />,
                            },
                        ]}
                    />
                </>
            </FlaggedFeature>
        </SceneContent>
    )
}
