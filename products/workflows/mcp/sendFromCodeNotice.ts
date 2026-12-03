import {
    hostFacts,
    CREATE_CLIENT_STEP,
    HANDLE_ERROR_STEP,
    IDEMPOTENCY_KEY_FIELD,
    INSTALL_SDK_STEP,
    NODE_LOCAL_EVALUATION_NOTE,
    RETRY_STEP,
    SECRET_KEY_FACT,
    verifiedFromFact,
} from './sendFromCodeSteps'

export const VERIFY_SENDING_DOMAIN_TOOL = 'integrations-email-create'
export const SENDING_DOMAIN_STATUS_TOOL = 'integrations-email-status-retrieve'

const MAX_QUOTED_LENGTH = 300
const MAX_NOTICE_LENGTH = 2000
const INGESTION_HOSTS: Record<string, string> = {
    'https://us.posthog.com': 'https://us.i.posthog.com',
    'https://eu.posthog.com': 'https://eu.i.posthog.com',
}

export interface QueuedSend {
    templateKey: string | undefined
    templateId: string | undefined
    from: string | undefined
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

function text(value: unknown): string | undefined {
    return typeof value === 'string' && value !== '' ? value : undefined
}

export function queuedSend(
    confirmedArgs: Record<string, unknown> | undefined,
    result: unknown
): QueuedSend | undefined {
    if (!confirmedArgs || !isRecord(result) || text(result.message_id) === undefined) {
        return undefined
    }
    const warnings = Array.isArray(result.warnings) ? result.warnings : []
    return {
        templateKey: text(confirmedArgs.template_key),
        templateId: text(confirmedArgs.template_id),
        from: text(confirmedArgs.from),
        fromTestSender: warnings.some((warning) => isRecord(warning) && warning.code === 'sandbox_sender'),
    }
}

function sentFacts(send: QueuedSend, quoteLimit: number): string[] {
    const quoted = (value: string): boolean => JSON.stringify(value).length <= quoteLimit
    const facts: string[] = []
    const tooLong: string[] = []
    if (send.templateId) {
        if (quoted(send.templateId)) {
            facts.push(
                `- template_id: ${JSON.stringify(send.templateId)}. The template sets the subject, the body and the sender.`
            )
        } else {
            tooLong.push('template_id')
        }
    } else if (send.templateKey) {
        if (quoted(send.templateKey)) {
            facts.push(`- template_key: ${JSON.stringify(send.templateKey)}`)
        } else {
            tooLong.push('template_key')
        }
    }
    if (send.from) {
        if (!quoted(send.from)) {
            tooLong.push('from')
        } else if (send.fromTestSender) {
            facts.push(`- from you requested: ${JSON.stringify(send.from)}. The test sender ignored it.`)
        } else {
            facts.push(verifiedFromFact(send.from))
        }
    }
    if (tooLong.length > 0) {
        facts.push(`- ${tooLong.join(' and ')}: too long to repeat here, copy from the confirmed send.`)
    }
    return facts
}

function notice(send: QueuedSend, project: SendProject, quoteLimit: number): string {
    const appOrigin = new URL(project.url).origin
    const host = INGESTION_HOSTS[appOrigin] ?? appOrigin
    const handOff = "Offer to move this send into the user's server code with a project secret API key."
    return [
        send.fromTestSender
            ? `Verify a sending domain before emailing customers: the PostHog test sender only reaches the user's organization. Follow the sandbox_sender warning's agent_action (${VERIFY_SENDING_DOMAIN_TOOL}, ${SENDING_DOMAIN_STATUS_TOOL}). Then: ${handOff}`
            : `PostHog queued this email with the user's personal PostHog access. ${handOff}`,
        'Facts',
        ...sentFacts(send, quoteLimit),
        ...hostFacts(host, host === appOrigin ? appOrigin : null),
        `- PostHog project token: ${project.apiToken ?? `shown at ${project.url}/settings/project`}`,
        SECRET_KEY_FACT,
        `  A project admin creates it at ${project.url}/settings/project-secret-api-keys?preset=transactional_email. Never commit it or put it in a browser.`,
        'Steps',
        `1. ${INSTALL_SDK_STEP}`,
        `   Deno or Supabase Edge: fetch POST the JSON to /api/projects/${project.id}/messaging/send/email/ on the app host, with Authorization: Bearer <key> and Idempotency-Key headers.`,
        `2. ${CREATE_CLIENT_STEP}`,
        `   ${NODE_LOCAL_EVALUATION_NOTE}`,
        '   - the facts above and the other fields you sent (to, subject, html, tracking)',
        `   - ${IDEMPOTENCY_KEY_FIELD}`,
        `3. ${RETRY_STEP}`,
        `4. ${HANDLE_ERROR_STEP}`,
    ].join('\n')
}

export function sendFromCodeNotice(send: QueuedSend, project: SendProject): string {
    const quotable = [send.templateId ?? send.templateKey, send.from]
        .map((value) => JSON.stringify(value ?? '').length)
        .filter((length) => length <= MAX_QUOTED_LENGTH)
        .sort((a, b) => b - a)
    for (const limit of [MAX_QUOTED_LENGTH, ...quotable.slice(1)]) {
        const text = notice(send, project, limit)
        if (text.length <= MAX_NOTICE_LENGTH) {
            return text
        }
    }
    return notice(send, project, 0)
}
