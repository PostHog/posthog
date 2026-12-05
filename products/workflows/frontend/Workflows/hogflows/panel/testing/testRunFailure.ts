import posthog from 'posthog-js'

import { lemonToast } from '@posthog/lemon-ui'

import {
    ApiError,
    NetworkError,
    isBrowserNetworkFailure,
    readableErrorMessage,
    shouldReportApiFailure,
} from 'lib/api-error'

import type { HogFlowAction } from '../../types'

const TEST_RUN_FAILED_MESSAGE = 'Error testing workflow'

export function testRunFailureMessage(error: unknown): string {
    if (error instanceof NetworkError || isBrowserNetworkFailure(error)) {
        return "Couldn't reach PostHog, so the test didn't run. Check your connection and run the test again."
    }
    const reason = serverReason(error)
    return reason ? `${TEST_RUN_FAILED_MESSAGE}: ${reason}` : `${TEST_RUN_FAILED_MESSAGE}. Run the test again.`
}

// Only a server response carries text written for the user. `api.ts` also wraps a client-side throw
// in an `ApiError`, with no status and the original error as `data`, and that text is for developers.
function serverReason(error: unknown): string | undefined {
    if (!(error instanceof ApiError) || typeof error.status !== 'number') {
        return undefined
    }
    const reason = readableErrorMessage(error.data)
    if (reason) {
        return reason
    }
    // The executor reports a crashed run as a list of messages, which the backend passes through.
    const messages: unknown = error.data?.message
    if (Array.isArray(messages)) {
        return messages.filter((message) => typeof message === 'string' && message).join(', ') || undefined
    }
    return undefined
}

export function reportTestRunFailure(error: unknown, stepType: HogFlowAction['type'] | null): void {
    lemonToast.error(testRunFailureMessage(error))
    if (shouldReportApiFailure(error)) {
        posthog.captureException(error, {
            scope: 'workflowTestRun',
            workflow_test_step_type: stepType,
            status: error instanceof ApiError ? error.status : undefined,
        })
    }
}
