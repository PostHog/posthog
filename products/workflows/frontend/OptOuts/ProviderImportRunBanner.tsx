import { useActions, useValues } from 'kea'

import { LemonBanner } from '@posthog/lemon-ui'

import type { ProviderImportRunApi } from 'products/messaging/frontend/generated/api.schemas'

import { providerImportBannerLogic } from './providerImportBannerLogic'
import { providerImportLogic } from './providerImportLogic'
import type { ImportEntryPoint } from './providerImportOrder'

function stepsDone(run: ProviderImportRunApi): string {
    const done = run.steps.filter((step) => step.status === 'completed' || step.status === 'failed').length
    return `${done} of ${run.steps.length} ${run.steps.length === 1 ? 'step' : 'steps'} done`
}

/** Shows an import that runs in the background, and how it ended, while the import window is closed. */
export function ProviderImportRunBanner({ entryPoint }: { entryPoint: ImportEntryPoint }): JSX.Element | null {
    const { activeImportRuns, finishedImportRuns, isImportModalOpen, importProviders } =
        useValues(providerImportBannerLogic)
    const { dismissFinishedImportRun } = useActions(providerImportBannerLogic)
    const { openImportModal } = useActions(providerImportLogic)
    const openResults = (run: ProviderImportRunApi): void => {
        dismissFinishedImportRun(run.id)
        openImportModal(run.provider, entryPoint, true)
    }

    if (isImportModalOpen || (activeImportRuns.length === 0 && finishedImportRuns.length === 0)) {
        return null
    }
    const labelOf = (run: ProviderImportRunApi): string =>
        importProviders?.find((provider) => provider.key === run.provider)?.label ?? run.provider

    return (
        // Sticks right under the scene title, which sticks 1rem above the scroll area's top on wide scenes only.
        <div className="sticky top-0 @2xl/main-content:top-[calc(var(--scene-title-section-height)-var(--spacing)*4)] z-10 flex flex-col gap-2 bg-primary">
            {activeImportRuns.map((run) => (
                <div key={run.id} data-attr={`${run.provider}-import-banner-running`}>
                    <LemonBanner
                        type="info"
                        action={{
                            children: 'View progress',
                            onClick: () => openImportModal(run.provider, entryPoint, true),
                            'data-attr': `${run.provider}-import-banner-view-progress`,
                        }}
                    >
                        <span>Importing from {labelOf(run)}. </span>
                        <span translate="no">{stepsDone(run)}.</span>
                    </LemonBanner>
                </div>
            ))}
            {finishedImportRuns.map((run) =>
                run.status === 'completed' ? (
                    <div key={run.id} data-attr={`${run.provider}-import-banner-finished`}>
                        <LemonBanner
                            type="success"
                            onClose={() => dismissFinishedImportRun(run.id)}
                            action={{
                                children: 'See results',
                                onClick: () => openResults(run),
                                'data-attr': `${run.provider}-import-banner-see-results`,
                            }}
                        >
                            Your {labelOf(run)} import finished.
                        </LemonBanner>
                    </div>
                ) : (
                    <div key={run.id} data-attr={`${run.provider}-import-banner-failed`}>
                        <LemonBanner
                            type="error"
                            onClose={() => dismissFinishedImportRun(run.id)}
                            action={{
                                children: 'See what failed',
                                onClick: () => openResults(run),
                                'data-attr': `${run.provider}-import-banner-see-failures`,
                            }}
                        >
                            Some {labelOf(run)} import steps failed.
                        </LemonBanner>
                    </div>
                )
            )}
        </div>
    )
}
