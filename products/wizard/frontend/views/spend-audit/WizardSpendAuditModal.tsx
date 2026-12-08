import { useActions, useValues } from 'kea'
import { useState } from 'react'

import { useInterval } from 'lib/hooks/useInterval'

import { type WizardSpendAuditLogicProps, wizardSpendAuditLogic } from './wizardSpendAuditLogic'
import { WizardSpendAuditModalView } from './WizardSpendAuditModalView'

export function WizardSpendAuditModal(props: WizardSpendAuditLogicProps): JSX.Element {
    const logic = wizardSpendAuditLogic(props)
    const {
        isModalOpen,
        view,
        repository,
        githubIntegration,
        connectGitHubUrl,
        setupError,
        createRunRequestLoading,
        createError,
        run,
        runActive,
        runTasks,
        runArtifacts,
        runDataIsLoading,
        runDataError,
    } = useValues(logic)
    const { closeModal, connectGitHub, setRepository, startAudit, retrySetup, runAgain, loadRunData } =
        useActions(logic)
    const [now, setNow] = useState(Date.now)
    useInterval(() => setNow(Date.now()), isModalOpen && runActive ? 1000 : null)

    return (
        <WizardSpendAuditModalView
            isOpen={isModalOpen}
            view={view}
            repository={repository}
            githubIntegrationId={githubIntegration?.id ?? null}
            connectGitHubUrl={connectGitHubUrl}
            setupError={setupError}
            creating={createRunRequestLoading}
            createError={createError}
            run={run}
            tasks={runTasks}
            artifacts={runArtifacts}
            runDataLoading={runDataIsLoading}
            runDataError={runDataError}
            now={now}
            onClose={closeModal}
            onConnectGitHub={connectGitHub}
            onRepositoryChange={setRepository}
            onStart={startAudit}
            onRetrySetup={retrySetup}
            onRunAgain={runAgain}
            onRetryRunData={() => run && loadRunData(run, { force: true })}
        />
    )
}
