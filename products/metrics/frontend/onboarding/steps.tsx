import { Suspense } from 'react'

import { lazyWithRetry } from 'lib/utils/retryImport'
import { MetricsSDKInstructions } from 'scenes/onboarding/flows/control/sdks/metrics/MetricsSDKInstructions'
import { OnboardingInstallStep } from 'scenes/onboarding/flows/control/sdks/OnboardingInstallStep'
import { type ProductOnboardingProvider } from 'scenes/onboarding/flows/control/types'

import { ProductKey } from '~/queries/schema/schema-general'
import { OnboardingStepKey } from '~/types'

// Lazy so the metrics detection logic and the scene logic it reaches stay out of the onboarding
// chunk that every product's flow loads.
const MetricsOnboardingListeningIndicator = lazyWithRetry(() =>
    import('./MetricsOnboardingListeningIndicator').then((m) => ({ default: m.MetricsOnboardingListeningIndicator }))
)

export const metricsOnboarding: ProductOnboardingProvider = {
    steps: (ctx) => [
        {
            id: `${OnboardingStepKey.INSTALL}:${ProductKey.METRICS}`,
            productKey: ProductKey.METRICS,
            stepKey: OnboardingStepKey.INSTALL,
            role: ctx.role,
            // No dedupKey with Logs: both send over OTel, but the install steps are not
            // functionally identical. Metrics is OTLP/scrape-agent only; Logs offers 10
            // SDK-specific flows (Node.js, Python, Go, Java, mobile) plus its own OTel
            // config. Sharing a key would collapse the two and drop the loser's
            // instruction map depending on which product is primary.
            render: () => (
                <OnboardingInstallStep
                    sdkInstructionMap={MetricsSDKInstructions}
                    hideInstallationCheck
                    header={
                        <Suspense fallback={null}>
                            <MetricsOnboardingListeningIndicator />
                        </Suspense>
                    }
                />
            ),
        },
    ],
}
