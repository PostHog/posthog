import { useActions, useValues } from 'kea'
import { ReactNode } from 'react'

import { IconCloud, IconGithub, IconTerminal } from '@posthog/icons'
import { Button, Spinner } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import {
    WizardOnboardingCloudRunProps,
    wizardOnboardingCloudRunLogic,
} from 'products/wizard/frontend/views/onboarding/wizardOnboardingCloudRunLogic'

import { New01RepositorySelect } from './New01RepositorySelect'

export function New01CloudSetup({
    children,
    ...props
}: WizardOnboardingCloudRunProps & { children: ReactNode }): JSX.Element {
    const logic = wizardOnboardingCloudRunLogic(props)
    const {
        mode,
        runActive,
        repository,
        githubIntegration,
        setupLoading,
        setupError,
        startLabel,
        program,
        createRunRequestLoading,
        createError,
        connectGitHubUrl,
    } = useValues(logic)
    const { setMode, setRepository, startCloudRun, retrySetup } = useActions(logic)

    return (
        <div className="space-y-4" data-attr="wizard-onboarding-cloud-options">
            <div role="group" aria-label="Wizard setup method" className="flex flex-wrap gap-2">
                <Button
                    aria-pressed={mode === 'cloud'}
                    variant={mode === 'cloud' ? 'secondary' : 'default'}
                    onClick={() => setMode('cloud')}
                    data-attr="wizard-mode-cloud"
                >
                    <IconCloud /> Open a pull request
                </Button>
                <Button
                    aria-pressed={mode === 'local'}
                    variant={mode === 'local' ? 'secondary' : 'default'}
                    onClick={() => setMode('local')}
                    data-attr="wizard-mode-local"
                >
                    <IconTerminal /> Run it yourself
                </Button>
            </div>
            {mode === 'local' ? (
                children
            ) : (
                <div className="space-y-3" data-attr="wizard-cloud-run-block">
                    <p className="text-muted-foreground">The setup agent opens a pull request for you to review.</p>
                    {runActive ? (
                        <p role="status">Setup is in progress. You can continue onboarding while it runs.</p>
                    ) : setupLoading ? (
                        <Spinner />
                    ) : setupError ? (
                        <div>
                            <p role="alert">{setupError}</p>
                            <Button onClick={retrySetup}>Retry</Button>
                        </div>
                    ) : !program ? (
                        <p role="status">
                            Cloud setup is unavailable. Select Run it yourself to use the local command.
                        </p>
                    ) : !githubIntegration ? (
                        <Button
                            variant="outline"
                            render={<LinkPrimitive to={connectGitHubUrl} disableClientSideRouting />}
                            data-attr="wizard-cloud-run-connect-github"
                        >
                            <IconGithub /> Connect GitHub
                        </Button>
                    ) : (
                        <div className="flex flex-wrap items-center gap-2">
                            <New01RepositorySelect
                                integrationId={githubIntegration.id}
                                value={repository}
                                onChange={setRepository}
                            />
                            <Button
                                variant="primary"
                                onClick={startCloudRun}
                                loading={createRunRequestLoading}
                                disabledReason={!repository ? 'Select a repository first' : undefined}
                                data-attr="wizard-cloud-run-open-pr"
                            >
                                {startLabel}
                            </Button>
                            {createError && (
                                <p role="alert" className="w-full text-destructive">
                                    {createError}
                                </p>
                            )}
                        </div>
                    )}
                </div>
            )}
        </div>
    )
}
