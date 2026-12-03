import {
    hostFacts,
    CREATE_CLIENT_STEP,
    HANDLE_ERROR_STEP,
    IDEMPOTENCY_KEY_FIELD,
    INSTALL_SDK_STEP,
    NODE_LOCAL_EVALUATION_NOTE,
    RETRY_STEP,
    SECRET_KEY_FACT,
} from './sendFromCodeSteps'

export const VERIFY_SENDING_DOMAIN_TOOL = 'integrations-email-create'
export const SENDING_DOMAIN_STATUS_TOOL = 'integrations-email-status-retrieve'

const MAX_NOTICE_LENGTH = 2000
const INGESTION_HOSTS: Record<string, string> = {
    'https://us.posthog.com': 'https://us.i.posthog.com',
    'https://eu.posthog.com': 'https://eu.i.posthog.com',
}

export interface QueuedSend {
    fromTemplate: boolean
    fromRequested: boolean
    fromTestSender: boolean
}

export interface SendProject {
    id: string
    url: string
    apiToken: string | undefined
}

function isRecord(value: unknown): value is Record<string, unknown> {
    return typeof value === 'object' && value !== null
}

function hasText(value: unknown): boolean {
    return typeof value === 'string' && value !== ''
}

export function queuedSend(
    confirmedArgs: Record<string, unknown> | undefined,
    result: unknown
): QueuedSend | undefined {
    if (!confirmedArgs || !isRecord(result) || !hasText(result.message_id)) {
        return undefined
    }
    const warnings = Array.isArray(result.warnings) ? result.warnings : []
    return {
        fromTemplate: hasText(confirmedArgs.template_id),
        fromRequested: hasText(confirmedArgs.from),
        fromTestSender: warnings.some((warning) => isRecord(warning) && warning.code === 'sandbox_sender'),
    }
}

function notice(send: QueuedSend, project: SendProject, withFetch: boolean, hostByLink: boolean): string {
    const appOrigin = new URL(project.url).origin
    const host = INGESTION_HOSTS[appOrigin] ?? appOrigin
    const handOff = "offer to move this send into the user's server code with a project secret API key."
    return [
        send.fromTestSender
            ? `The test sender only reaches the user's organization. First verify a sending domain with the sandbox_sender warning's agent_action (${VERIFY_SENDING_DOMAIN_TOOL}, ${SENDING_DOMAIN_STATUS_TOOL}), then ${handOff}`
            : `PostHog queued this email with the user's personal PostHog access. Now ${handOff}`,
        'Facts',
        ...(send.fromTestSender && send.fromRequested
            ? ['- The test sender ignored your from address. Use one on the verified domain.']
            : []),
        ...hostFacts(host, host === appOrigin ? appOrigin : null).map((line) =>
            hostByLink ? line.replace(appOrigin, 'the origin of the key link below') : line
        ),
        `- PostHog project token: ${project.apiToken ?? 'shown in the project settings'}`,
        SECRET_KEY_FACT,
        `  A project admin creates it at ${project.url}/settings/project-secret-api-keys?preset=transactional_email. Never commit it or send it to a browser.`,
        'Steps',
        `1. ${INSTALL_SDK_STEP}`,
        ...(withFetch
            ? [
                  `   Deno or Supabase Edge: fetch POST JSON to ${appOrigin}/api/projects/${project.id}/messaging/send/email/ with headers Content-Type: application/json, Authorization: Bearer <key>, Idempotency-Key.`,
              ]
            : []),
        `2. ${CREATE_CLIENT_STEP}`,
        `   ${NODE_LOCAL_EVALUATION_NOTE}`,
        send.fromTemplate
            ? '   - every field you sent with a value: template_id is templateId/TemplateID, message_data is templateData/template_data/TemplateData'
            : '   - every field you sent with a value, such as template_key, from, html or text, sensitive and tracking',
        `   - ${IDEMPOTENCY_KEY_FIELD}`,
        `3. ${RETRY_STEP}`,
        `4. ${HANDLE_ERROR_STEP}`,
    ].join('\n')
}

export function sendFromCodeNotice(send: QueuedSend, project: SendProject): string {
    for (const withFetch of [true, false]) {
        const text = notice(send, project, withFetch, false)
        if (text.length <= MAX_NOTICE_LENGTH) {
            return text
        }
    }
    return notice(send, project, false, true)
}
