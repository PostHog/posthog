// PROTOTYPE (throwaway, branch prototype/messaging-overview only). Every value here is invented sample data.
import { urls } from 'scenes/urls'

export type Source = 'workflow' | 'broadcast' | 'transactional'
export type SourceFilter = 'all' | Source
export type EmailStatus = 'sending' | 'delivered' | 'opened' | 'clicked' | 'bounced' | 'rejected'

export const SOURCE_LABEL: Record<Source, string> = {
    workflow: 'Workflow',
    broadcast: 'Broadcast',
    transactional: 'Transactional',
}

export const SOURCE_FILTER_OPTIONS: { value: SourceFilter; label: string }[] = [
    { value: 'all', label: 'All' },
    { value: 'workflow', label: 'Workflows' },
    { value: 'broadcast', label: 'Broadcasts' },
    { value: 'transactional', label: 'Transactional' },
]

export const STATUS_TAG: Record<
    EmailStatus,
    { label: string; type: 'success' | 'danger' | 'warning' | 'highlight' | 'muted' | 'completion' }
> = {
    sending: { label: 'Sending', type: 'muted' },
    delivered: { label: 'Delivered', type: 'success' },
    opened: { label: 'Opened', type: 'highlight' },
    clicked: { label: 'Clicked', type: 'completion' },
    bounced: { label: 'Bounced', type: 'danger' },
    rejected: { label: 'Rejected', type: 'warning' },
}

export const SENDER = {
    domain: 'mail.acme.example',
    fromAddress: 'Acme App <hello@mail.acme.example>',
    sandboxFrom: 'Acme App <test@sandbox.posthog.example>',
}

export const SENDING_DOMAINS = [
    { domain: 'mail.acme.example', status: 'verified' as const, note: 'SPF, DKIM and DMARC all pass' },
    { domain: 'news.acme.example', status: 'verified' as const, note: 'Used by broadcasts' },
    { domain: 'acme-app.example', status: 'pending' as const, note: 'DKIM record not found yet' },
]

export const TIER = {
    name: 'Tier 2',
    dailyLimit: 10000,
    usedToday: 3412,
    explanation:
        'You can send up to 10,000 emails a day. Your limit goes up after 14 days with bounces under 2% and spam complaints under 0.1%.',
    nextReview: 'Next review in 6 days',
}

export const REPUTATION = {
    bounceRate: 0.8,
    complaintRate: 0.02,
    bounceExplanation: 'Share of emails in the last 30 days that a mail server refused. Keep it under 2%.',
    complaintExplanation: 'Share of delivered emails marked as spam in the last 30 days. Keep it under 0.1%.',
}

export const REJECTIONS = [
    {
        code: 'recipient_suppressed',
        count: 12,
        meaning: 'The address is on your suppression list after an earlier bounce or spam complaint.',
    },
    {
        code: 'recipient_unreachable',
        count: 7,
        meaning: 'The address has no working mail server, so PostHog did not try to send.',
    },
    {
        code: 'transactional_email_paused',
        count: 2,
        meaning: 'The transactional email was paused when your code called it.',
    },
]
export const REJECTION_TOTAL = REJECTIONS.reduce((sum, r) => sum + r.count, 0)

export interface Kpis {
    sent: number
    delivered: number
    opened: number
    clicked: number
}

export const KPIS: Record<SourceFilter, Kpis> = {
    all: { sent: 48210, delivered: 47186, opened: 19340, clicked: 2988 },
    workflow: { sent: 21430, delivered: 20990, opened: 9412, clicked: 1503 },
    broadcast: { sent: 18200, delivered: 17842, opened: 6624, clicked: 1129 },
    transactional: { sent: 8580, delivered: 8354, opened: 3304, clicked: 356 },
}

export const KPI_DEFINITIONS: Record<keyof Kpis, string> = {
    sent: 'Emails PostHog handed to a mail server.',
    delivered: 'Sent emails the recipient’s mail server accepted.',
    opened: 'Delivered emails opened at least once.',
    clicked: 'Delivered emails with at least one link clicked.',
}

export interface TimelineStep {
    label: string
    minutesAgo: number
    detail?: string
    tone?: 'danger' | 'warning'
}

export interface SentEmail {
    id: string
    source: Source
    sourceName: string
    recipient: string
    subject: string
    status: EmailStatus
    minutesAgo: number
    preview: string
    timeline: TimelineStep[]
}

function timelineFor(status: EmailStatus, minutesAgo: number, source: Source): TimelineStep[] {
    const steps: TimelineStep[] = [
        {
            label: source === 'transactional' ? 'API call received' : 'Queued',
            minutesAgo: minutesAgo + 1,
        },
    ]
    if (status === 'rejected') {
        steps.push({
            label: 'Rejected',
            minutesAgo,
            detail: 'recipient_suppressed: the address bounced on an earlier send.',
            tone: 'warning',
        })
        return steps
    }
    steps.push({ label: 'Sent', minutesAgo })
    if (status === 'sending') {
        return steps
    }
    if (status === 'bounced') {
        steps.push({ label: 'Bounced', minutesAgo, detail: '550 5.1.1 mailbox does not exist', tone: 'danger' })
        return steps
    }
    steps.push({ label: 'Delivered', minutesAgo })
    if (status === 'opened' || status === 'clicked') {
        steps.push({ label: 'Opened', minutesAgo: Math.max(0, minutesAgo - 4) })
    }
    if (status === 'clicked') {
        steps.push({ label: 'Clicked “Get started”', minutesAgo: Math.max(0, minutesAgo - 5) })
    }
    return steps
}

const RAW_EMAILS: Omit<SentEmail, 'timeline'>[] = [
    {
        id: 'e1',
        source: 'transactional',
        sourceName: 'Password reset',
        recipient: 'jamie@example.com',
        subject: 'Reset your Acme App password',
        status: 'delivered',
        minutesAgo: 2,
        preview: 'Hi Jamie, someone asked to reset your password. The link below works for 30 minutes.',
    },
    {
        id: 'e2',
        source: 'workflow',
        sourceName: 'Welcome series',
        recipient: 'priya@example.org',
        subject: 'Welcome to Acme App',
        status: 'clicked',
        minutesAgo: 9,
        preview: 'Thanks for signing up. Here are three things to try in your first week.',
    },
    {
        id: 'e3',
        source: 'transactional',
        sourceName: 'Magic link sign-in',
        recipient: 'old-address@example.net',
        subject: 'Your sign-in link',
        status: 'rejected',
        minutesAgo: 14,
        preview: 'Click the button below to sign in to Acme App.',
    },
    {
        id: 'e4',
        source: 'broadcast',
        sourceName: 'December launch announcement',
        recipient: 'sam@example.com',
        subject: 'New in Acme App: shared workspaces',
        status: 'opened',
        minutesAgo: 38,
        preview: 'You can now invite your team to one shared workspace. Here is how it works.',
    },
    {
        id: 'e5',
        source: 'workflow',
        sourceName: 'Trial expiring nudge',
        recipient: 'lee@example.com',
        subject: 'Your trial ends in 3 days',
        status: 'delivered',
        minutesAgo: 52,
        preview: 'Your Acme App trial ends on Friday. Pick a plan to keep your projects.',
    },
    {
        id: 'e6',
        source: 'workflow',
        sourceName: 'Welcome series',
        recipient: 'nobody@bounce.example',
        subject: 'Welcome to Acme App',
        status: 'bounced',
        minutesAgo: 75,
        preview: 'Thanks for signing up. Here are three things to try in your first week.',
    },
    {
        id: 'e7',
        source: 'transactional',
        sourceName: 'Invoice receipt',
        recipient: 'billing@example.org',
        subject: 'Receipt for invoice INV-0042',
        status: 'opened',
        minutesAgo: 96,
        preview: 'Thanks for your payment. Your receipt is attached.',
    },
    {
        id: 'e8',
        source: 'broadcast',
        sourceName: 'December launch announcement',
        recipient: 'alex@example.net',
        subject: 'New in Acme App: shared workspaces',
        status: 'clicked',
        minutesAgo: 130,
        preview: 'You can now invite your team to one shared workspace. Here is how it works.',
    },
    {
        id: 'e9',
        source: 'workflow',
        sourceName: 'Onboarding day 3 tips',
        recipient: 'priya@example.org',
        subject: 'Three tips for day 3',
        status: 'sending',
        minutesAgo: 0,
        preview: 'You have been with us for three days. These tips help most teams.',
    },
    {
        id: 'e10',
        source: 'workflow',
        sourceName: 'Re-engage dormant users',
        recipient: 'morgan@example.com',
        subject: 'We saved your spot',
        status: 'delivered',
        minutesAgo: 210,
        preview: 'It has been a while. Your projects are still here when you want them.',
    },
]

export const SENT_EMAILS: SentEmail[] = RAW_EMAILS.map((email) => ({
    ...email,
    timeline: timelineFor(email.status, email.minutesAgo, email.source),
})).sort((a, b) => a.minutesAgo - b.minutesAgo)

export function makeTestEmail(recipient: string, subject: string): SentEmail {
    return {
        id: `test-${Date.now()}`,
        source: 'transactional',
        sourceName: 'Test send',
        recipient,
        subject,
        status: 'sending',
        minutesAgo: 0,
        preview: 'This is a test email from Acme App, sent from the PostHog sandbox sender.',
        timeline: timelineFor('sending', 0, 'transactional'),
    }
}

export function deliverTestEmail(email: SentEmail): SentEmail {
    return { ...email, status: 'delivered', timeline: timelineFor('delivered', 0, 'transactional') }
}

export type ItemStatus = 'live' | 'scheduled' | 'draft' | 'paused' | 'attention'
export type CreatedVia = 'web' | 'mcp' | 'api'

export interface MessagingItem {
    id: string
    name: string
    source: Source
    status: ItemStatus
    createdVia: CreatedVia
    sent30d: number
    summary: string
    href: string
}

export const ITEMS: MessagingItem[] = [
    {
        id: 'i1',
        name: 'Magic link sign-in',
        source: 'transactional',
        status: 'attention',
        createdVia: 'api',
        sent30d: 2140,
        summary: '9 calls rejected in 7 days, most for suppressed addresses',
        href: urls.transactional(),
    },
    {
        id: 'i2',
        name: 'Welcome series',
        source: 'workflow',
        status: 'live',
        createdVia: 'mcp',
        sent30d: 8820,
        summary: 'Trigger: user signed up · 3 emails over 7 days',
        href: urls.workflows(),
    },
    {
        id: 'i3',
        name: 'Trial expiring nudge',
        source: 'workflow',
        status: 'live',
        createdVia: 'web',
        sent30d: 1904,
        summary: 'Trigger: trial ends in 3 days · 1 email',
        href: urls.workflows(),
    },
    {
        id: 'i4',
        name: 'Password reset',
        source: 'transactional',
        status: 'live',
        createdVia: 'api',
        sent30d: 3480,
        summary: 'Sent from your backend with one API call',
        href: urls.transactional(),
    },
    {
        id: 'i5',
        name: 'Invoice receipt',
        source: 'transactional',
        status: 'live',
        createdVia: 'mcp',
        sent30d: 960,
        summary: 'Sent from your backend with one API call',
        href: urls.transactional(),
    },
    {
        id: 'i6',
        name: 'Weekly product digest',
        source: 'broadcast',
        status: 'scheduled',
        createdVia: 'mcp',
        sent30d: 0,
        summary: 'Sends Monday 09:00 to “Active users” (4,210 people)',
        href: urls.broadcasts(),
    },
    {
        id: 'i7',
        name: 'Re-engage dormant users',
        source: 'workflow',
        status: 'paused',
        createdVia: 'web',
        sent30d: 640,
        summary: 'Paused by you 2 days ago',
        href: urls.workflows(),
    },
    {
        id: 'i8',
        name: 'Beta invite',
        source: 'broadcast',
        status: 'draft',
        createdVia: 'web',
        sent30d: 0,
        summary: 'No audience picked yet',
        href: urls.broadcasts(),
    },
]

export const CREATED_VIA_LABEL: Record<CreatedVia, string | null> = {
    web: null,
    mcp: 'Made by an agent (MCP)',
    api: 'Made from code (API)',
}

export const DNS_RECORDS = [
    { type: 'TXT', name: 'acme-app.example', value: 'v=spf1 include:spf.posthog.example ~all', purpose: 'SPF' },
    {
        type: 'CNAME',
        name: 'ph1._domainkey.acme-app.example',
        value: 'ph1.dkim.posthog.example',
        purpose: 'DKIM',
    },
    { type: 'TXT', name: '_dmarc.acme-app.example', value: 'v=DMARC1; p=none;', purpose: 'DMARC' },
]

export const MCP_PROMPT =
    'Use the PostHog MCP to create a transactional email called "Password reset" with a reset link variable, then show me the code to send it from my Node backend.'

export const NODE_SNIPPET = `import { PostHog } from 'posthog-node'

const posthog = new PostHog('<project_token>', {
    secretKey: process.env.POSTHOG_PROJECT_SECRET_API_KEY,
    enableLocalEvaluation: false,
})

const { data, error } = await posthog.emails.send({
    templateKey: 'password-reset',
    to: 'jamie@example.com',
    distinctId: 'jamie-distinct-id',
})`

export const PYTHON_SNIPPET = `import os

from posthog import Posthog

posthog = Posthog(
    "<project_token>",
    secret_key=os.environ["POSTHOG_PROJECT_SECRET_API_KEY"],
)

result = posthog.emails.send(
    template_key="password-reset",
    to="jamie@example.com",
    distinct_id="jamie-distinct-id",
)`

export const LINKS = {
    workflows: urls.workflows(),
    workflowNew: urls.workflowNew(),
    broadcasts: urls.broadcasts(),
    broadcastNew: urls.broadcastNew(),
    transactional: urls.transactional(),
    transactionalNew: urls.transactionalNew(),
    transactionalLog: urls.transactionalLog(),
    templates: urls.workflows('library'),
    channels: urls.workflows('channels'),
    optOuts: urls.workflows('opt-outs'),
    suppression: urls.workflows('suppression'),
    reputation: urls.workflows('reputation'),
    settings: urls.workflows('settings'),
    persons: urls.persons(),
    replay: urls.replay(),
}

export function formatNumber(value: number): string {
    return value.toLocaleString('en-US')
}

export function percent(part: number, whole: number): string {
    return whole === 0 ? '0%' : `${((part / whole) * 100).toFixed(1)}%`
}
