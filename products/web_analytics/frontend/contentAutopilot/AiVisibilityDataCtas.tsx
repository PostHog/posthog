import { useActions, useValues } from 'kea'
import { router } from 'kea-router'

import {
    Button,
    Callout,
    CalloutActions,
    CalloutClose,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    CalloutTitle,
} from '@posthog/quill'

import { urls } from 'scenes/urls'

import { ProductKey } from '~/queries/schema/schema-general'
import { OnboardingStepKey } from '~/types'

import { aiVisibilityDataCtasLogic } from './aiVisibilityDataCtasLogic'
import type { DataCta } from './dataCtas'

const CTA_COPY: Record<DataCta, { title: string; description: string; action: string; url: () => string }> = {
    pageviews: {
        title: 'Send pageviews',
        description: 'See the visits AI assistants send to your site.',
        action: 'Set up web analytics',
        url: () => urls.onboarding({ productKey: ProductKey.WEB_ANALYTICS, stepKey: OnboardingStepKey.INSTALL }),
    },
    search_console: {
        title: 'Connect Google Search Console',
        description: 'Compare search clicks with AI answers.',
        action: 'Connect',
        url: () => urls.dataWarehouseSourceNew('GoogleSearchConsole'),
    },
    logs: {
        title: 'Send server logs',
        description: 'See which AI crawlers fetch your pages.',
        action: 'Set up logs',
        url: () => urls.onboarding({ productKey: ProductKey.LOGS, stepKey: OnboardingStepKey.INSTALL }),
    },
}

export const AiVisibilityDataCtas = (): JSX.Element | null => {
    const { ctas } = useValues(aiVisibilityDataCtasLogic)
    const { dismissCta, openCta } = useActions(aiVisibilityDataCtasLogic)

    if (ctas.length === 0) {
        return null
    }

    return (
        <div className="grid grid-cols-1 gap-2 lg:grid-cols-3" data-attr="ai-visibility-data-ctas">
            {ctas.map((cta) => {
                const copy = CTA_COPY[cta]
                return (
                    <Callout key={cta} tone="info" data-attr={`ai-visibility-data-cta-${cta}`}>
                        <CalloutIcon />
                        <CalloutContent>
                            <CalloutTitle>{copy.title}</CalloutTitle>
                            <CalloutDescription>{copy.description}</CalloutDescription>
                        </CalloutContent>
                        <CalloutActions>
                            <Button
                                variant="outline"
                                onClick={() => {
                                    openCta(cta)
                                    router.actions.push(copy.url())
                                }}
                                data-attr={`ai-visibility-data-cta-${cta}-open`}
                            >
                                {copy.action}
                            </Button>
                        </CalloutActions>
                        <CalloutClose
                            onClick={() => dismissCta(cta)}
                            data-attr={`ai-visibility-data-cta-${cta}-dismiss`}
                        />
                    </Callout>
                )
            })}
        </div>
    )
}
