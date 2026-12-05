import { escapeRegex } from 'lib/utils/actions'

interface KnownLogo {
    /** Words a service account name can contain. Each matches whole words, so a name like "precursor" or "Argonaut" does not match Cursor or Argo. */
    names: string[]
    /** A file in `frontend/public/services`. */
    file: string
    /** The image is a full square or round icon with its own background, so it fills the avatar. */
    tile?: boolean
    /** The mark is a single dark color, so it needs inverting to stay visible on a dark surface. */
    invertInDark?: boolean
}

export interface ServiceAccountLogo extends Pick<KnownLogo, 'tile' | 'invertInDark'> {
    src: string
}

// The first entry that matches wins, so a name like "Azure OpenAI evals" shows OpenAI rather than Azure.
const KNOWN_LOGOS: KnownLogo[] = [
    { names: ['claude', 'anthropic'], file: 'anthropic.svg', invertInDark: true },
    { names: ['openai', 'chatgpt', 'codex', 'gpt'], file: 'openai.svg', invertInDark: true },
    { names: ['gemini', 'jules'], file: 'gemini.svg' },
    { names: ['cursor', 'grok build'], file: 'cursor.svg' },
    { names: ['devin'], file: 'devin_ai.png', invertInDark: true },
    { names: ['mistral', 'le chat'], file: 'mistral_ai.svg' },
    { names: ['cohere'], file: 'cohere.png' },
    { names: ['groq'], file: 'groq.png', tile: true },
    { names: ['hugging face', 'huggingface'], file: 'hugging_face.png', tile: true },
    { names: ['together ai', 'together.ai'], file: 'together_ai.png' },
    { names: ['fireworks'], file: 'fireworks_ai.svg' },
    { names: ['lovable'], file: 'lovable.png' },
    { names: ['openrouter'], file: 'openrouter.svg' },
    { names: ['cody'], file: 'cody.svg' },
    { names: ['sourcegraph'], file: 'sourcegraph.png' },
    { names: ['elevenlabs', 'eleven labs'], file: 'elevenlabs.svg', invertInDark: true },
    { names: ['retell'], file: 'retell_ai.png', tile: true },
    { names: ['decagon'], file: 'decagon.png', tile: true },
    { names: ['browserbase'], file: 'browserbase.svg' },
    { names: ['browser use'], file: 'browser_use.png', tile: true },
    { names: ['e2b'], file: 'e2b.png', tile: true },
    { names: ['langfuse'], file: 'langfuse.svg' },
    { names: ['langsmith', 'langchain'], file: 'langsmith.svg', invertInDark: true },
    { names: ['helicone'], file: 'helicone.svg', invertInDark: true },
    { names: ['litellm'], file: 'litellm.png', tile: true },
    { names: ['scale ai'], file: 'scale_ai.png', tile: true },
    { names: ['n8n'], file: 'n8n.png', tile: true },
    { names: ['zapier'], file: 'zapier.png', tile: true },
    { names: ['workato'], file: 'workato.png', tile: true },
    { names: ['gumloop'], file: 'gumloop.png', tile: true },
    { names: ['windmill'], file: 'windmill.svg' },
    { names: ['trigger.dev'], file: 'trigger_dev.png', tile: true },
    { names: ['inngest'], file: 'inngest.svg' },
    { names: ['temporal'], file: 'temporal.png', tile: true },
    { names: ['github', 'copilot'], file: 'github.png', invertInDark: true },
    { names: ['gitlab'], file: 'gitlab.png' },
    { names: ['bitbucket'], file: 'bitbucket.png', tile: true },
    { names: ['circleci', 'circle ci'], file: 'circleci.png', tile: true },
    { names: ['jenkins'], file: 'jenkins.png', tile: true },
    { names: ['buildkite'], file: 'buildkite.png', tile: true },
    { names: ['travis'], file: 'travis_ci.png', tile: true },
    { names: ['teamcity'], file: 'teamcity.png', invertInDark: true },
    { names: ['bitrise'], file: 'bitrise.png' },
    { names: ['codemagic'], file: 'codemagic.png', tile: true },
    { names: ['harness'], file: 'harness.png' },
    { names: ['argo'], file: 'argocd.png' },
    { names: ['octopus'], file: 'octopus_deploy.png', tile: true },
    { names: ['spacelift'], file: 'spacelift.png', tile: true },
    { names: ['terraform'], file: 'terraform_cloud.png', tile: true },
    { names: ['pulumi'], file: 'pulumi_cloud.png', tile: true },
    { names: ['depot'], file: 'depot.png', tile: true },
    { names: ['vercel'], file: 'vercel.png', tile: true },
    { names: ['netlify'], file: 'netlify.svg' },
    { names: ['fly.io'], file: 'fly_io.svg', invertInDark: true },
    { names: ['heroku'], file: 'heroku.svg', invertInDark: true },
    { names: ['cloudflare'], file: 'cloudflare.png' },
    { names: ['aws', 'amazon web services'], file: 'aws.png', invertInDark: true },
    { names: ['azure'], file: 'azure.png' },
    { names: ['google cloud', 'gcp'], file: 'google-cloud.png' },
    { names: ['dagster'], file: 'dagster_cloud.png', tile: true },
    { names: ['airbyte'], file: 'airbyte.png', tile: true },
    { names: ['hightouch'], file: 'hightouch.png', tile: true },
    { names: ['rudderstack'], file: 'rudderstack.png', tile: true },
    { names: ['dbt'], file: 'dbt.png', tile: true },
    { names: ['snowflake'], file: 'snowflake.png' },
    { names: ['databricks'], file: 'databricks.png' },
    { names: ['bigquery'], file: 'bigquery.png' },
    { names: ['supabase'], file: 'supabase.png', tile: true },
    { names: ['sentry'], file: 'sentry.png', tile: true },
    { names: ['datadog'], file: 'datadog.svg' },
    { names: ['grafana'], file: 'grafana.png', tile: true },
    { names: ['pagerduty'], file: 'pagerduty.png', tile: true },
    { names: ['incident.io'], file: 'incident_io.png', tile: true },
    { names: ['linear'], file: 'linear.png', tile: true },
    { names: ['jira'], file: 'jira.svg' },
    { names: ['slack'], file: 'slack.png' },
    { names: ['notion'], file: 'notion.svg', invertInDark: true },
    { names: ['zendesk'], file: 'zendesk.svg', invertInDark: true },
    { names: ['intercom'], file: 'intercom.png', invertInDark: true },
    { names: ['hubspot'], file: 'hubspot.png', tile: true },
    { names: ['salesforce'], file: 'salesforce.png', tile: true },
    { names: ['stripe'], file: 'stripe.png', tile: true },
    { names: ['modal'], file: 'modal.png', tile: true },
    { names: ['kestra'], file: 'kestra.png', tile: true },
    { names: ['prefect'], file: 'prefect_cloud.png', tile: true },
    { names: ['astronomer', 'airflow'], file: 'astronomer.png', tile: true },
]

let matchers: { pattern: RegExp; logo: ServiceAccountLogo }[] | undefined
const logosByName = new Map<string, ServiceAccountLogo | null>()

export function serviceAccountLogo(name: string): ServiceAccountLogo | null {
    let logo = logosByName.get(name)
    if (logo === undefined) {
        logo = findLogo(name)
        logosByName.set(name, logo)
    }
    return logo
}

function findLogo(name: string): ServiceAccountLogo | null {
    // Built on first use, so pages without a service account never compile the patterns.
    matchers ??= KNOWN_LOGOS.map(({ names, file, tile, invertInDark }) => ({
        // Letters and digits continue a word; anything else, including `_` and `-`, ends it, so "github_actions" matches.
        pattern: new RegExp(
            `(?<![a-z0-9])(?:${names.map((alias) => escapeRegex(alias).replace(/ /g, '[\\s_-]?')).join('|')})(?![a-z0-9])`,
            'i'
        ),
        logo: { src: `/static/services/${file}`, tile, invertInDark },
    }))
    return matchers.find(({ pattern }) => pattern.test(name))?.logo ?? null
}
