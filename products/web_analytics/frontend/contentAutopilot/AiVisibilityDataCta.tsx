import { useActions } from 'kea'

import * as chartPng from '@posthog/brand/hoggies/png/chart'
import * as magnifyingGlassPng from '@posthog/brand/hoggies/png/magnifying-glass'
import * as robotPng from '@posthog/brand/hoggies/png/robot'

import { pngHoggie } from 'lib/brand/hoggies'
import { ProductIntroduction } from 'lib/components/ProductIntroduction/ProductIntroduction'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { urls } from 'scenes/urls'

import { ProductKey } from '~/queries/schema/schema-general'
import { OnboardingStepKey } from '~/types'

import { aiVisibilityDataCtasLogic } from './aiVisibilityDataCtasLogic'
import type { DataCta } from './dataCtas'

const CTAS: Record<
    DataCta,
    {
        title: string
        description: string
        action: string
        to: () => string
        hog: React.ComponentType<{ className?: string }>
    }
> = {
    pageviews: {
        title: 'See AI referral traffic',
        description: 'Send pageviews to count the visits AI assistants send to each cited page.',
        action: 'Set up web analytics',
        to: () => urls.onboarding({ productKey: ProductKey.WEB_ANALYTICS, stepKey: OnboardingStepKey.INSTALL }),
        hog: pngHoggie(chartPng),
    },
    logs: {
        title: 'See AI crawler hits',
        description: 'Send server logs to count how often AI crawlers fetch each cited page.',
        action: 'Set up logs',
        to: () => urls.onboarding({ productKey: ProductKey.LOGS, stepKey: OnboardingStepKey.INSTALL }),
        hog: pngHoggie(robotPng),
    },
    search_console: {
        title: 'See Google searches for your keywords',
        description: 'Connect Google Search Console to add impressions, clicks and rank to each keyword.',
        action: 'Connect Google Search Console',
        to: () => urls.dataWarehouseSourceNew('GoogleSearchConsole'),
        hog: pngHoggie(magnifyingGlassPng),
    },
}

/** A call to action for one data source. The page decides when its data is missing. */
export const AiVisibilityDataCta = ({ cta }: { cta: DataCta }): JSX.Element => {
    const { dismissCta, openCta } = useActions(aiVisibilityDataCtasLogic)
    const { title, description, action, to, hog } = CTAS[cta]
    return (
        <ProductIntroduction
            thingName={`ai visibility ${cta.replace('_', ' ')}`}
            titleOverride={title}
            description={description}
            customHog={hog}
            hogClassName="w-20 lg:w-20"
            className="my-0 p-4"
            actionElementOverride={
                <>
                    <LemonButton
                        type="primary"
                        size="small"
                        to={to()}
                        onClick={() => openCta(cta)}
                        data-attr={`ai-visibility-data-cta-${cta}-open`}
                    >
                        {action}
                    </LemonButton>
                    <LemonButton
                        type="tertiary"
                        size="small"
                        onClick={() => dismissCta(cta)}
                        data-attr={`ai-visibility-data-cta-${cta}-dismiss`}
                    >
                        Dismiss
                    </LemonButton>
                </>
            }
        />
    )
}
