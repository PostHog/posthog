import { Collapsible, CollapsibleContent, CollapsibleTrigger, Separator } from '@posthog/quill'

import { BaseCurrency } from 'lib/components/BaseCurrency/BaseCurrency'

import { LegacyOAuthReconnectBanner } from '../LegacyOAuthReconnectBanner'
import { AttributionSettings } from './AttributionSettings'
import { ConversionGoalsConfiguration } from './ConversionGoalsConfiguration'
import { ExternalDataSourceConfiguration } from './ExternalDataSourceConfiguration'
import { MarketingIntegrationAdvancedSettings } from './MarketingIntegrationAdvancedSettings'

export function QuillMarketingAnalyticsSettings({ hideBaseCurrency }: { hideBaseCurrency: boolean }): JSX.Element {
    return (
        <div className="flex flex-col gap-6">
            <LegacyOAuthReconnectBanner />
            <ExternalDataSourceConfiguration />
            <Separator />
            <ConversionGoalsConfiguration />
            <Separator />
            <AttributionSettings />
            {!hideBaseCurrency && (
                <>
                    <Separator />
                    <BaseCurrency />
                </>
            )}
            <Separator />
            <Collapsible variant="folder">
                <CollapsibleTrigger>Advanced marketing settings</CollapsibleTrigger>
                <CollapsibleContent className="pt-2">
                    <MarketingIntegrationAdvancedSettings />
                </CollapsibleContent>
            </Collapsible>
        </div>
    )
}
