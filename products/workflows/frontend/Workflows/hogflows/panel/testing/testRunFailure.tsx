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
        return "Couldn't reach PostHog, so we can't tell whether the test ran. Check your connection before you run it again."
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
    // The shown reason can echo workflow content, such as a sender address, so analytics gets the fixed prefix
    // and session replay blocks the toast text.
    lemonToast.error(<span className="ph-no-capture ph-replay-block">{testRunFailureMessage(error)}</span>, {
        capturedMessage: TEST_RUN_FAILED_MESSAGE,
    })
    if (!shouldReportApiFailure(error)) {
        return
    }
    const properties = { scope: 'workflowTestRun', workflow_test_step_type: stepType }
    if (error instanceof ApiError && typeof error.status === 'number') {
        // An `ApiError` takes its message from the response body, which can echo workflow content. Only the
        // status and the request id leave the browser, and the request id joins the backend logs of the run.
        posthog.captureException(new Error(TEST_RUN_FAILED_MESSAGE), {
            ...properties,
            status: error.status,
            http_request_id: error.requestId,
        })
        return
    }
    posthog.captureException(error, properties)
}
