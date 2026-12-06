import { Check, CircleDashed, ExternalLink, GitPullRequest, RefreshCw, X } from 'lucide-react'
import { useCallback, useState } from 'react'

import { Button, Spinner, Text } from '@posthog/quill'

import { type HomeTrack, trackAction } from '../track'
import {
    SETUP_AGENT_FIRST_POLL_MS,
    SETUP_AGENT_POLL_LIMIT_MS,
    type SetupAgentOutcome,
    setupAgentOutcome,
    type SetupAgentStatus,
    type SetupAgentTask,
    type StartedRun,
} from './github-path'
import { LinkButton } from './LinkButton'
import type { OpenLink } from './open-link'
import type { PostHogToolCaller } from './posthog-tools'
import { type SetupAgentStopReason, useSetupAgentStatus } from './useSetupAgentStatus'

type RunPhase =
    | { state: 'polling' }
    | { state: 'finished'; status: SetupAgentStatus }
    | { state: 'stopped'; reason: SetupAgentStopReason }

const TRY_ANOTHER_WAY = 'Try again, or use another option on this page.'

function progressMessage(status: SetupAgentStatus | null, repository: string): string {
    if (status?.status === 'created') {
        return 'The setup agent is queued.'
    }
    switch (status?.stage) {
        case 'preparing_workspace':
            return `The setup agent is cloning ${repository}.`
        case 'selecting_app':
            return 'The setup agent is choosing which app in the repository to set up. If it finds more than one, you can pick it in PostHog.'
        case 'executing_wizard':
            return 'The setup agent is adding PostHog to the code.'
        case 'creating_artifacts':
            return 'The setup agent is opening a pull request.'
        default:
            return 'The setup agent is starting a cloud workspace.'
    }
}

function finishedMessage(outcome: SetupAgentOutcome, errorCode: string | null, repository: string): string {
    if (outcome === 'no_changes') {
        return `The setup agent finished without changing any files. PostHog may already be set up in ${repository}.`
    }
    if (outcome === 'cancelled') {
        return 'The setup agent run was canceled.'
    }
    switch (errorCode) {
        case 'repository_access_failed':
            return `PostHog couldn't access ${repository}. Give PostHog's GitHub app access to it, then try again.`
        case 'workspace_preparation_failed':
            return `The setup agent couldn't clone ${repository}. ${TRY_ANOTHER_WAY}`
        case 'provisioning_failed':
        case 'dispatch_failed':
            return "PostHog couldn't start a cloud workspace for the setup agent. Try again later."
        case 'artifact_creation_failed':
            return `The setup agent made changes but couldn't open a pull request. Check that PostHog's GitHub app can write to ${repository}, then try again.`
        case 'timeout':
            return `The setup agent took too long and stopped. ${TRY_ANOTHER_WAY}`
        default:
            return `The setup agent couldn't finish. ${TRY_ANOTHER_WAY}`
    }
}

const STOP_MESSAGES: Record<SetupAgentStopReason, string> = {
    errors: "Couldn't get the setup agent's status.",
    time_limit: 'Stopped checking on the setup agent.',
    unsupported: 'Ask in the chat how the setup agent is doing.',
}

export function SetupAgentRun({
    run,
    caller,
    openLink,
    track,
    onRestart,
}: {
    run: StartedRun
    caller: PostHogToolCaller | null
    openLink: OpenLink
    track: HomeTrack
    onRestart: () => void
}): JSX.Element {
    const [status, setStatus] = useState<SetupAgentStatus | null>(null)
    const [phase, setPhase] = useState<RunPhase>({ state: 'polling' })
    const [pollWindow, setPollWindow] = useState(() => ({
        deadline: Date.now() + SETUP_AGENT_POLL_LIMIT_MS,
        firstDelayMs: SETUP_AGENT_FIRST_POLL_MS,
    }))

    const onFinish = useCallback((finished: SetupAgentStatus) => {
        setStatus(finished)
        setPhase({ state: 'finished', status: finished })
    }, [])
    const onStop = useCallback((reason: SetupAgentStopReason) => setPhase({ state: 'stopped', reason }), [])

    useSetupAgentStatus({
        caller,
        runId: run.runId,
        active: phase.state === 'polling',
        deadline: pollWindow.deadline,
        firstDelayMs: pollWindow.firstDelayMs,
        onStatus: setStatus,
        onFinish,
        onStop,
    })

    const checkAgain = (): void => {
        setPollWindow({ deadline: Date.now() + SETUP_AGENT_POLL_LIMIT_MS, firstDelayMs: 0 })
        setPhase({ state: 'polling' })
        trackAction(track, 'check_again', { check: 'setup_agent' })
    }

    const followRun = run.url ? (
        <LinkButton url={run.url} openLink={openLink}>
            Follow the run in PostHog
            <ExternalLink />
        </LinkButton>
    ) : null

    if (phase.state === 'finished') {
        const pullRequestUrl = phase.status.pullRequestUrl
        if (pullRequestUrl) {
            return (
                <div className="flex flex-col gap-3">
                    <div role="status" className="flex items-center gap-2 text-sm text-success-foreground">
                        <GitPullRequest className="size-4" />
                        <span>The setup agent opened a pull request in {run.repository}.</span>
                    </div>
                    <Text size="sm" variant="muted">
                        Review and merge it, then deploy your app to send the first event.
                    </Text>
                    <LinkButton
                        url={pullRequestUrl}
                        openLink={openLink}
                        variant="primary"
                        onOpen={() => trackAction(track, 'open_pull_request')}
                    >
                        Review the pull request
                        <ExternalLink />
                    </LinkButton>
                </div>
            )
        }
        const outcome = setupAgentOutcome(phase.status)
        return (
            <div className="flex flex-col gap-3">
                <Text size="sm" variant={outcome === 'failed' ? 'destructive' : 'muted'} role="status">
                    {finishedMessage(outcome, phase.status.errorCode, run.repository)}
                </Text>
                <div className="flex flex-wrap gap-2">
                    <Button variant="outline" onClick={onRestart}>
                        <RefreshCw />
                        {outcome === 'no_changes' ? 'Choose another repository' : 'Try again'}
                    </Button>
                    {followRun}
                </div>
            </div>
        )
    }

    return (
        <div className="flex flex-col gap-3">
            {phase.state === 'polling' ? (
                <div role="status" className="flex items-center gap-2 text-sm text-muted-foreground">
                    <Spinner />
                    <span>{progressMessage(status, run.repository)}</span>
                </div>
            ) : (
                <Text size="sm" variant="muted" role="status">
                    {STOP_MESSAGES[phase.reason]}
                </Text>
            )}
            {status && status.tasks.length > 0 ? <TaskList tasks={status.tasks} /> : null}
            <div className="flex flex-wrap gap-2">
                {phase.state === 'stopped' && phase.reason !== 'unsupported' ? (
                    <Button variant="outline" onClick={checkAgain}>
                        <RefreshCw />
                        Check again
                    </Button>
                ) : null}
                {followRun}
            </div>
        </div>
    )
}

function TaskList({ tasks }: { tasks: SetupAgentTask[] }): JSX.Element {
    return (
        <ul className="flex flex-col gap-1 text-sm" aria-label="Setup agent tasks">
            {tasks.map((task, index) => (
                <li key={`${index}-${task.name}`} className="flex items-center gap-2">
                    <TaskIcon status={task.status} />
                    <span className={task.status === 'completed' ? 'text-muted-foreground' : undefined}>
                        {task.name}
                    </span>
                </li>
            ))}
        </ul>
    )
}

function TaskIcon({ status }: { status: string }): JSX.Element {
    switch (status) {
        case 'completed':
            return <Check className="size-4 shrink-0 text-success-foreground" aria-label="Done" />
        case 'running':
            return <Spinner className="shrink-0" aria-label="In progress" />
        case 'failed':
            return <X className="size-4 shrink-0 text-destructive-foreground" aria-label="Failed" />
        default:
            return <CircleDashed className="size-4 shrink-0 text-muted-foreground" aria-label="Not started" />
    }
}
