import {
    hostFacts,
    CREATE_CLIENT_STEP,
    HANDLE_ERROR_STEP,
    IDEMPOTENCY_KEY_FIELD,
    INSTALL_SDK_STEP,
    NODE_LOCAL_EVALUATION_NOTE,
    RETRY_STEP,
    SECRET_KEY_FACT,
    SEND_FROM_CODE_DOCS_URL,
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

type SentValue = 'template' | 'from'

function sentFacts(send: QueuedSend, omitted: ReadonlySet<SentValue>): string[] {
    const quoted = (name: SentValue, value: string): boolean =>
        !omitted.has(name) && JSON.stringify(value).length <= MAX_QUOTED_LENGTH
    const facts: string[] = []
    const tooLong: string[] = []
    const template = send.templateId
        ? { name: 'template_id', value: send.templateId }
        : send.templateKey
          ? { name: 'template_key', value: send.templateKey }
          : undefined
    if (template) {
        if (quoted('template', template.value)) {
            facts.push(`- ${template.name}: ${JSON.stringify(template.value)}`)
        } else {
            tooLong.push(template.name)
        }
    }
    if (send.from) {
        if (!quoted('from', send.from)) {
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

function lead(send: QueuedSend): string {
    const handOff = "Offer to move this send into the user's server code with a project secret API key."
    return send.fromTestSender
        ? `The PostHog test sender only reaches the user's organization, so verify a sending domain first: follow the sandbox_sender warning's agent_action (${VERIFY_SENDING_DOMAIN_TOOL}, ${SENDING_DOMAIN_STATUS_TOOL}). Then: ${handOff}`
        : `PostHog queued this email with the user's personal PostHog access. ${handOff}`
}

function keyLink(project: SendProject): string {
    return `${project.url}/settings/project-secret-api-keys?preset=transactional_email`
}

function notice(send: QueuedSend, project: SendProject, omitted: ReadonlySet<SentValue>, withFetch: boolean): string {
    const appOrigin = new URL(project.url).origin
    const host = INGESTION_HOSTS[appOrigin] ?? appOrigin
    return [
        lead(send),
        'Facts',
        ...sentFacts(send, omitted),
        ...hostFacts(host, host === appOrigin ? appOrigin : null),
        `- PostHog project token: ${project.apiToken ?? 'shown in the project settings'}`,
        SECRET_KEY_FACT,
        `  A project admin creates it at ${keyLink(project)}. Never commit it or send it to a browser.`,
        'Steps',
        `1. ${INSTALL_SDK_STEP}`,
        ...(withFetch
            ? [
                  `   Deno or Supabase Edge: fetch POST JSON to ${appOrigin}/api/projects/${project.id}/messaging/send/email/ with headers Content-Type: application/json, Authorization: Bearer <key>, Idempotency-Key.`,
              ]
            : []),
        `2. ${CREATE_CLIENT_STEP}`,
        `   ${NODE_LOCAL_EVALUATION_NOTE}`,
        send.templateId
            ? '   - the facts above and every other field you sent with a value: template_id is templateId/TemplateID, message_data is templateData/template_data/TemplateData'
            : '   - the facts above and every other field you sent with a value, such as html or text, sensitive and tracking',
        `   - ${IDEMPOTENCY_KEY_FIELD}`,
        `3. ${RETRY_STEP}`,
        `4. ${HANDLE_ERROR_STEP}`,
    ].join('\n')
}

export function sendFromCodeNotice(send: QueuedSend, project: SendProject): string {
    const templateLength = JSON.stringify(send.templateId ?? send.templateKey ?? '').length
    const longerFirst: [SentValue, SentValue] =
        templateLength >= JSON.stringify(send.from ?? '').length ? ['template', 'from'] : ['from', 'template']
    const attempts: [SentValue[], boolean][] = [
        [[], true],
        [[], false],
        [[longerFirst[0]], false],
        [longerFirst, false],
    ]
    for (const [omitted, withFetch] of attempts) {
        const text = notice(send, project, new Set(omitted), withFetch)
        if (text.length <= MAX_NOTICE_LENGTH) {
            return text
        }
    }
    return `${lead(send)}\nA project admin creates the key at ${keyLink(project)}. Steps for each SDK: ${SEND_FROM_CODE_DOCS_URL}`
}
