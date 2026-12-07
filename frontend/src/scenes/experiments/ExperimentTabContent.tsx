import { useValues } from 'kea'

import { LemonBanner, LemonSkeleton, Link } from '@posthog/lemon-ui'

import type { FeatureFlagType } from '~/types'

import { CreateDraftExperimentCard } from 'products/experiments/frontend/components/ExperimentTabContent/CreateDraftExperimentCard'
import { RelatedExperimentsTable } from 'products/experiments/frontend/components/ExperimentTabContent/RelatedExperimentsTable'
import { featureFlagEligibleForExperiment, hasFreeExperimentRule } from 'products/experiments/frontend/utils'

import { experimentTabLogic } from './experimentTabLogic'

type ExperimentTabContentProps = {
    featureFlag: FeatureFlagType
    multipleExperimentsBannerMessage: React.ReactNode
}

export const ExperimentTabContent = ({
    featureFlag,
    multipleExperimentsBannerMessage,
}: ExperimentTabContentProps): JSX.Element | null => {
    /**
     * we only operate with existing feature flags, so id will never be null.
     */
    const { relatedExperiments, relatedExperimentsLoading } = useValues(
        experimentTabLogic({ featureFlagId: featureFlag.id! })
    )

    let eligibilityError: string | null = null
    try {
        featureFlagEligibleForExperiment(featureFlag)
    } catch (error) {
        eligibilityError = (error as Error).message
    }

    if (eligibilityError) {
        return (
            <div className="space-y-6">
                <LemonBanner type="warning">
                    <div className="flex flex-col gap-3">
                        <div>
                            {eligibilityError}&nbsp;
                            <Link to="https://posthog.com/docs/experiments/creating-an-experiment">
                                Learn more in the docs
                            </Link>
                            .
                        </div>
                    </div>
                </LemonBanner>
            </div>
        )
    }

    return (
        <div className="space-y-4">
            {relatedExperimentsLoading ? (
                <div className="border rounded p-4 bg-bg-light space-y-3">
                    <LemonSkeleton className="h-6 w-1/2" />
                    <LemonSkeleton className="h-4 w-3/4" />
                    <LemonSkeleton className="h-9 w-full" />
                    <LemonSkeleton className="h-9 w-32" />
                </div>
            ) : (
                // A flag with rules runs one experiment per experiment rule
                (relatedExperiments.length === 0 || hasFreeExperimentRule(featureFlag)) && (
                    <CreateDraftExperimentCard featureFlag={featureFlag} />
                )
            )}
            <RelatedExperimentsTable
                relatedExperiments={relatedExperiments}
                relatedExperimentsLoading={relatedExperimentsLoading}
                multipleExperimentsBannerMessage={multipleExperimentsBannerMessage}
            />
        </div>
    )
}
