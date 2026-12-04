import { useActions, useValues } from 'kea'

import { Button, Spinner } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import {
    formatArtifactSize,
    wizardRunActivityLabel,
    wizardRunIsActive,
} from 'products/wizard/frontend/lib/wizardRunDisplay'
import { wizardRunSyncLogic } from 'products/wizard/frontend/logics/wizardRunSyncLogic'
import { WizardInstallRunOutcome } from 'products/wizard/frontend/views/onboarding/components/WizardInstallRunOutcome'
import { onboardingWizardRunLogic } from 'products/wizard/frontend/views/onboarding/onboardingWizardRunLogic'

import { New01Sections } from './New01Sections'

export function New01WizardActivity({ projectId, userId }: { projectId: string; userId: number }): JSX.Element | null {
    const logic = onboardingWizardRunLogic({ projectId, userId, reuseActiveRun: true })
    const { run } = useValues(logic)
    const { clickArtifact } = useActions(logic)
    const sync = wizardRunSyncLogic({ projectId })
    const { tasksByRunId, artifactsByRunId, runDataErrors, runDataLoading } = useValues(sync)
    const { loadRunData } = useActions(sync)
    if (!run) {
        return null
    }

    const tasks = tasksByRunId[run.id] ?? []
    const artifacts = artifactsByRunId[run.id] ?? []
    const loading = runDataLoading[run.id]
    const error = runDataErrors[run.id]

    return (
        <New01Sections
            sections={[
                {
                    key: 'agent',
                    header: (
                        <span className="flex flex-wrap items-center gap-2">
                            {wizardRunIsActive(run) && <Spinner />}
                            Setup agent activity
                            <span className="text-muted-foreground ph-no-capture">
                                {wizardRunActivityLabel(run, tasks)}
                            </span>
                        </span>
                    ),
                    content: (
                        <div className="space-y-2" data-attr="wizard-install-sync">
                            <WizardInstallRunOutcome run={run} tasks={tasks} />
                            {loading && <Spinner />}
                            {error && (
                                <div className="flex flex-wrap items-center gap-2">
                                    <span role="alert">{error}</span>
                                    <Button
                                        onClick={() => loadRunData(run, { force: true })}
                                        loading={loading}
                                        data-attr="wizard-install-retry"
                                    >
                                        Try again
                                    </Button>
                                </div>
                            )}
                            {artifacts.map((artifact) =>
                                artifact.artifact_type === 'pull_request' ? (
                                    <Button
                                        key={artifact.id}
                                        variant="outline"
                                        render={<LinkPrimitive to={artifact.url} target="_blank" />}
                                        onClick={() => clickArtifact(artifact, 'artifact_list')}
                                        data-attr="wizard-install-artifact"
                                    >
                                        Pull request #{artifact.number}
                                    </Button>
                                ) : (
                                    <p key={artifact.id} className="text-muted-foreground">
                                        Git diff ({formatArtifactSize(artifact.size_bytes)})
                                    </p>
                                )
                            )}
                        </div>
                    ),
                },
            ]}
        />
    )
}
