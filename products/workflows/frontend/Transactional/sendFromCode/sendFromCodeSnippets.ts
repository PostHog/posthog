export type SendFromCodeSdk = 'node' | 'python' | 'curl'

export interface SendFromCodeSnippetInput {
    projectToken: string
    host: string
    appHost: string | null
    sendUrl: string
    from: string | null
    templateKey?: string
}

export interface SendFromCodeSnippet {
    install: string | null
    code: string
}

const INSTALL_FROM_FIRST_VERSION_WITH_CODE_SENDS: Record<SendFromCodeSdk, string | null> = {
    node: 'npm install posthog-node@6',
    python: 'pip install posthog~=8.0',
    curl: null,
}

const WELCOME_EXAMPLE = {
    templateKey: 'welcome',
    to: 'jane@example.com',
    distinctId: 'jane-distinct-id',
    subject: 'Welcome to Acme',
    html: '<p>Hi Jane, thanks for signing up.</p>',
    idempotencyKey: 'welcome-jane-distinct-id',
}

const API_IDEMPOTENCY_KEY_MAX_LENGTH = 255
const EXAMPLE_RECIPIENT_SUFFIX = '-jane-distinct-id'

function sendExample(templateKey: string | undefined): typeof WELCOME_EXAMPLE {
    return templateKey
        ? {
              ...WELCOME_EXAMPLE,
              templateKey,
              subject: 'Your subject',
              html: '<p>Your content</p>',
              idempotencyKey: `${templateKey.slice(0, API_IDEMPOTENCY_KEY_MAX_LENGTH - EXAMPLE_RECIPIENT_SUFFIX.length)}${EXAMPLE_RECIPIENT_SUFFIX}`,
          }
        : WELCOME_EXAMPLE
}

const shellSingleQuoted = (value: string): string => `'${value.replace(/'/g, `'\\''`)}'`

function nodeSnippet({ projectToken, host, appHost, from, templateKey }: SendFromCodeSnippetInput): string {
    const example = sendExample(templateKey)
    return `import { PostHog } from 'posthog-node'

const posthog = new PostHog(${JSON.stringify(projectToken)}, {
    host: ${JSON.stringify(host)},${appHost ? `\n    appHost: ${JSON.stringify(appHost)},` : ''}
    secretKey: process.env.POSTHOG_PROJECT_SECRET_API_KEY,
    // Sends email only, so skip polling flag definitions
    enableLocalEvaluation: false,
})

const { data, error } = await posthog.emails.send({
    templateKey: ${JSON.stringify(example.templateKey)},
    to: ${JSON.stringify(example.to)},
    distinctId: ${JSON.stringify(example.distinctId)},${from ? `\n    from: ${JSON.stringify(from)},` : ''}
    subject: ${JSON.stringify(example.subject)},
    html: ${JSON.stringify(example.html)},
    idempotencyKey: ${JSON.stringify(example.idempotencyKey)},
})
if (error) {
    throw error
}
console.log(data.id)`
}

function pythonSnippet({ projectToken, host, appHost, from, templateKey }: SendFromCodeSnippetInput): string {
    const example = sendExample(templateKey)
    return `import os

from posthog import Posthog

posthog = Posthog(
    ${JSON.stringify(projectToken)},
    host=${JSON.stringify(host)},${appHost ? `\n    app_host=${JSON.stringify(appHost)},` : ''}
    secret_key=os.environ["POSTHOG_PROJECT_SECRET_API_KEY"],
)

result = posthog.emails.send(
    template_key=${JSON.stringify(example.templateKey)},
    to=${JSON.stringify(example.to)},
    distinct_id=${JSON.stringify(example.distinctId)},${from ? `\n    from_=${JSON.stringify(from)},` : ''}
    subject=${JSON.stringify(example.subject)},
    html=${JSON.stringify(example.html)},
    idempotency_key=${JSON.stringify(example.idempotencyKey)},
)
print(result.id)`
}

function curlSnippet({ sendUrl, from, templateKey }: SendFromCodeSnippetInput): string {
    const example = sendExample(templateKey)
    const body = {
        template_key: example.templateKey,
        to: example.to,
        distinct_id: example.distinctId,
        ...(from ? { from } : {}),
        subject: example.subject,
        html: example.html,
    }
    return `curl -X POST ${sendUrl} \\
  -H "Authorization: Bearer $POSTHOG_PROJECT_SECRET_API_KEY" \\
  -H "Content-Type: application/json" \\
  -H "Idempotency-Key: ${example.idempotencyKey}" \\
  -d ${shellSingleQuoted(JSON.stringify(body, null, 2))}`
}

const BUILDERS: Record<SendFromCodeSdk, (input: SendFromCodeSnippetInput) => string> = {
    node: nodeSnippet,
    python: pythonSnippet,
    curl: curlSnippet,
}

export function sendFromCodeSnippet(sdk: SendFromCodeSdk, input: SendFromCodeSnippetInput): SendFromCodeSnippet {
    return { install: INSTALL_FROM_FIRST_VERSION_WITH_CODE_SENDS[sdk], code: BUILDERS[sdk](input) }
}
