import { useActions, useValues } from 'kea'

import { LemonBanner, LemonButton } from '@posthog/lemon-ui'

import { errorTrackingEditAccessDisabledReason } from '../../../utils'
import { ImportWizardStepActions } from './ImportWizardStepActions'
import { ImportWizardStepHeading } from './ImportWizardStepHeading'
import { describeImportPlan, importButtonLabel } from './sentryMigrationFormat'
import { importSummary, sentryMigrationLogic } from './sentryMigrationLogic'

export function SentryReviewStep(): JSX.Element {
    const { importPlan, importResult, importResultLoading, selectedItemIds } = useValues(sentryMigrationLogic)
    const { applyImport, goToPreviousStep, importAnotherProject } = useActions(sentryMigrationLogic)
    const editAccessDisabledReason = errorTrackingEditAccessDisabledReason()

    const changes = describeImportPlan(importPlan)

    return (
        <>
            <ImportWizardStepHeading
                title="Review and import"
                description="Check what changes in PostHog. You can change or remove anything you import later, on this page."
            />
            {importResult && (
                <LemonBanner
                    type="success"
                    action={{
                        children: 'Import another project',
                        onClick: importAnotherProject,
                        'data-attr': 'error-tracking-import-another-project',
                    }}
                >
                    {importSummary(importResult)}
                </LemonBanner>
            )}
            {changes.length > 0 ? (
                <ul className="list-disc pl-5 mb-0 flex flex-col gap-1">
                    {changes.map((change) => (
                        <li key={change} className="text-sm">
                            {change}
                        </li>
                    ))}
                </ul>
            ) : !importResult ? (
                <p className="text-sm text-secondary mb-0">
                    Nothing is selected. Go back and select the settings you want to import.
                </p>
            ) : null}
            <ImportWizardStepActions onBack={goToPreviousStep}>
                <LemonButton
                    type="primary"
                    onClick={applyImport}
                    loading={importResultLoading}
                    disabledReason={
                        editAccessDisabledReason ??
                        (changes.length === 0 ? 'Select at least one setting to import' : undefined)
                    }
                    data-attr="error-tracking-sentry-migration-import"
                >
                    {importButtonLabel(selectedItemIds.length)}
                </LemonButton>
            </ImportWizardStepActions>
        </>
    )
}
