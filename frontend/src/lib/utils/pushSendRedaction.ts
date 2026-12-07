import { redactReplayRequests } from './replayRequestRedaction'

const REDACTED_BODY = '[SessionRecording] body redacted as it holds the values of a push send'
// The API router also serves each route with a format suffix, such as `.json`.
const PUSH_SEND_PATH = /\/messaging\/send\/push(_batch)?(\.\w+)?\/?(\?|#|$)/
// A workflow, broadcast or destination test send, which carries the typed push content and the test person's properties.
const HOG_FLOW_TEST_SEND_PATH = /\/hog_(flows|functions)\/[^/?#]+\/invocations(\.\w+)?\/?(\?|#|$)/
// The push log lists each send's title and recipient, and its numbers name each push notification.
const PUSH_LOG_PATH = /\/transactional_push_log(\.\w+)?(\/[^?#]*)?(\?|#|$)/
// The email log lists each send's recipient address, as does one entry. Its counts and results hold no recipient.
const EMAIL_LOG_PATH = /\/transactional_email_log(\.\w+)?(\/(?!stats|results|impact(?!_sessions))[^?#]*)?(\?|#|$)/

const MESSAGE_TEMPLATES_PATH = /\/messaging_templates(\/|\.|\?|#|$)/
// A template body names its type, so a push template is told apart from an email one without parsing it.
const PUSH_TEMPLATE_BODY = /"type"\s*:\s*"push"|"push"\s*:\s*\{/

const isSet = (body: unknown): boolean => body !== undefined && body !== null

const textOf = (body: unknown): string => {
    if (typeof body === 'string') {
        return body
    }
    try {
        return JSON.stringify(body) ?? ''
    } catch {
        return ''
    }
}

// A workflow, its saved versions and a workflow template carry a push step's literal content in the step's inputs.
const HOG_FLOWS_PATH = /\/hog_flow(s|_templates)(\/|\.|\?|#|$)/
const NATIVE_PUSH_STEP = /"template-native-push"/

const holdsPushStep = (name: string, requestBody: unknown, responseBody: unknown): boolean =>
    HOG_FLOWS_PATH.test(name) &&
    (NATIVE_PUSH_STEP.test(textOf(requestBody)) || NATIVE_PUSH_STEP.test(textOf(responseBody)))

// Literal push content, links and custom data, which can be private, and a sensitive template is no exception.
const holdsPushTemplate = (name: string, requestBody: unknown, responseBody: unknown): boolean =>
    MESSAGE_TEMPLATES_PATH.test(name) &&
    (PUSH_TEMPLATE_BODY.test(textOf(requestBody)) || PUSH_TEMPLATE_BODY.test(textOf(responseBody)))

// A workflow's sends and run logs come through the query endpoint, and name each recipient and what they were sent.
const QUERY_PATH = /\/query(\/[^/?#]*)?(\.\w+)?\/?(\?|#|$)/
const WORKFLOW_RUNS_QUERY = /\blog_entries\b|\bhog_invocation_results\b/

const holdsWorkflowRuns = (name: string, requestBody: unknown): boolean =>
    QUERY_PATH.test(name) && WORKFLOW_RUNS_QUERY.test(textOf(requestBody))

function redactPushSend(request: unknown): unknown {
    if (!request || typeof request !== 'object') {
        return request
    }
    const { name, requestBody, responseBody } = request as Record<string, unknown>
    if (
        typeof name !== 'string' ||
        !(
            [PUSH_SEND_PATH, HOG_FLOW_TEST_SEND_PATH, PUSH_LOG_PATH, EMAIL_LOG_PATH].some((path) => path.test(name)) ||
            holdsPushTemplate(name, requestBody, responseBody) ||
            holdsPushStep(name, requestBody, responseBody) ||
            holdsWorkflowRuns(name, requestBody)
        )
    ) {
        return request
    }
    // A log search is part of a recipient's distinct ID or email address.
    const scrubbedName =
        PUSH_LOG_PATH.test(name) || EMAIL_LOG_PATH.test(name)
            ? name.replace(/([?&]search=)[^&#]*/g, '$1[redacted]')
            : name
    if (!isSet(requestBody) && !isSet(responseBody) && scrubbedName === name) {
        return request
    }
    // A test send's response can echo the push it sent in its logs.
    return {
        ...request,
        name: scrubbedName,
        ...(isSet(requestBody) ? { requestBody: REDACTED_BODY } : {}),
        ...(isSet(responseBody) ? { responseBody: REDACTED_BODY } : {}),
    }
}

// A test send holds whatever the person typed, such as a login code, under names the SDK's scrubbing doesn't know.
export const redactPushSendsInReplay = redactReplayRequests(redactPushSend)
