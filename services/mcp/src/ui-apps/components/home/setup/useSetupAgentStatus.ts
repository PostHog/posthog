import { useEffect } from 'react'

import {
    SETUP_AGENT_POLL_INTERVAL_MS,
    type SetupAgentPollAnswer,
    setupAgentPollStep,
    type SetupAgentStatus,
} from './github-path'
import { type PostHogToolCaller, toolJson } from './posthog-tools'

const STATUS_TOOL = 'wizard-install-status'

export type SetupAgentStopReason = 'errors' | 'unsupported' | 'time_limit'

export function useSetupAgentStatus({
    caller,
    runId,
    active,
    deadline,
    firstDelayMs,
    onStatus,
    onFinish,
    onStop,
}: {
    caller: PostHogToolCaller | null
    runId: string
    active: boolean
    deadline: number
    firstDelayMs: number
    onStatus: (status: SetupAgentStatus) => void
    onFinish: (status: SetupAgentStatus) => void
    onStop: (reason: SetupAgentStopReason) => void
}): void {
    useEffect(() => {
        if (!caller || !active) {
            return
        }
        let timer: ReturnType<typeof setTimeout> | undefined
        let stopped = false
        let failures = 0

        const poll = async (): Promise<void> => {
            if (stopped) {
                return
            }
            if (Date.now() >= deadline) {
                stopped = true
                onStop('time_limit')
                return
            }
            if (document.visibilityState !== 'hidden') {
                let answer: SetupAgentPollAnswer
                try {
                    answer = { json: toolJson(await caller(STATUS_TOOL, { run_id: runId }, 'read')) }
                } catch (error) {
                    answer = { error }
                }
                if (stopped) {
                    return
                }
                const step = setupAgentPollStep(answer, failures)
                if (step.state === 'finished') {
                    stopped = true
                    onFinish(step.status)
                    return
                }
                if (step.state === 'stopped') {
                    stopped = true
                    onStop(step.reason)
                    return
                }
                failures = step.failures
                if (step.status) {
                    onStatus(step.status)
                }
            }
            timer = setTimeout(() => void poll(), SETUP_AGENT_POLL_INTERVAL_MS)
        }

        timer = setTimeout(() => void poll(), firstDelayMs)
        return () => {
            stopped = true
            clearTimeout(timer)
        }
    }, [caller, runId, active, deadline, firstDelayMs, onStatus, onFinish, onStop])
}
