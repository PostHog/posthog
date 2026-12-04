// PROTOTYPE (throwaway, branch prototype/messaging-overview only). Every value here is invented sample data.
// Round 2: the overview lists messages, never individual sends. A message is one email or push notification
// (a workflow step, a broadcast, or a transactional message) with stats for a timeframe against the one before.
import { dayjs } from 'lib/dayjs'
import { urls } from 'scenes/urls'

export type Timeframe = '24h' | '7d' | '30d' | '90d'
export type ChannelFilter = 'all' | MessageChannel
export type MessageChannel = 'email' | 'push'
export type Source = 'workflow' | 'broadcast' | 'transactional'
export type SourceFilter = 'all' | Source
export type MessageGroup = 'attention' | 'live' | 'scheduled' | 'paused' | 'draft'
export type CreatedVia = 'web' | 'mcp' | 'api'
export type GoalEvent = 'user_activated' | 'upgraded_plan' | 'first_dashboard_created'
export type AnomalyKind = 'bounce_spike' | 'click_drop' | 'no_device_jump'

export const TIMEFRAMES: { value: Timeframe; label: string }[] = [
    { value: '24h', label: '24h' },
    { value: '7d', label: '7d' },
    { value: '30d', label: '30d' },
    { value: '90d', label: '90d' },
]

export const TIMEFRAME_LABEL: Record<Timeframe, string> = {
    '24h': 'last 24 hours',
    '7d': 'last 7 days',
    '30d': 'last 30 days',
    '90d': 'last 90 days',
}

export const CHANNEL_OPTIONS: { value: ChannelFilter; label: string }[] = [
    { value: 'all', label: 'All' },
    { value: 'email', label: 'Email' },
    { value: 'push', label: 'Push' },
]

export const SOURCE_OPTIONS: { value: SourceFilter; label: string }[] = [
    { value: 'all', label: 'All types' },
    { value: 'workflow', label: 'Workflows' },
    { value: 'broadcast', label: 'Broadcasts' },
    { value: 'transactional', label: 'Transactional' },
]

export const SOURCE_LABEL: Record<Source, string> = {
    workflow: 'Workflow',
    broadcast: 'Broadcast',
    transactional: 'Transactional',
}

export const GOALS: { value: GoalEvent; label: string }[] = [
    { value: 'user_activated', label: 'user_activated' },
    { value: 'upgraded_plan', label: 'upgraded_plan' },
    { value: 'first_dashboard_created', label: 'first_dashboard_created' },
]
export const GOAL_WINDOW_DAYS = 7

export const GROUPS: { value: MessageGroup; label: string }[] = [
    { value: 'attention', label: 'Needs attention' },
    { value: 'live', label: 'Live' },
    { value: 'scheduled', label: 'Scheduled' },
    { value: 'paused', label: 'Paused' },
    { value: 'draft', label: 'Drafts' },
]

export const CREATED_VIA_LABEL: Record<CreatedVia, string | null> = {
    web: null,
    mcp: 'MCP',
    api: 'API',
}

export interface Message {
    id: string
    name: string
    channel: MessageChannel
    source: Source
    sourceName: string
    group: MessageGroup
    createdVia: CreatedVia
    /** Email subject, or push title. */
    subject: string
    body: string
    cta?: string
    schedule?: string
    /** Average sends a day. Broadcasts send on `sendDays` only. */
    daily: number
    sendDays?: number[]
    bounceRate: number
    openRate: number
    clickRate: number
    noDeviceRate?: number
    failedRate?: number
    /** Share of people who clicked (email) or tapped (push) that did the goal within the window. */
    convClicked: Record<GoalEvent, number>
    /** Share of delivered sends with no click that did the goal anyway. */
    convNoClick: Record<GoalEvent, number>
    prevFactor: number
    anomaly?: { kind: AnomalyKind; title: string; detail: string; lastDays: number }
}

const conv = (activated: number, upgraded: number, dashboard: number): Record<GoalEvent, number> => ({
    user_activated: activated,
    upgraded_plan: upgraded,
    first_dashboard_created: dashboard,
})

export const MESSAGES: Message[] = [
    {
        id: 'm-welcome',
        name: 'Welcome to Acme App',
        channel: 'email',
        source: 'workflow',
        sourceName: 'Welcome series · step 1',
        group: 'live',
        createdVia: 'mcp',
        subject: 'Welcome to Acme App',
        body: 'Thanks for signing up. Here are three things to try in your first week, starting with your first project.',
        cta: 'Create your first project',
        daily: 290,
        bounceRate: 0.007,
        openRate: 0.54,
        clickRate: 0.16,
        convClicked: conv(0.46, 0.05, 0.38),
        convNoClick: conv(0.17, 0.02, 0.11),
        prevFactor: 0.86,
    },
    {
        id: 'm-trial',
        name: 'Your trial ends in 3 days',
        channel: 'email',
        source: 'workflow',
        sourceName: 'Trial expiring nudge',
        group: 'live',
        createdVia: 'web',
        subject: 'Your trial ends in 3 days',
        body: 'Your Acme App trial ends on Friday. Pick a plan to keep your projects and your team’s work.',
        cta: 'Choose a plan',
        daily: 64,
        bounceRate: 0.009,
        openRate: 0.49,
        clickRate: 0.12,
        convClicked: conv(0.22, 0.24, 0.12),
        convNoClick: conv(0.08, 0.05, 0.06),
        prevFactor: 1.04,
    },
    {
        id: 'm-reset',
        name: 'Reset your password',
        channel: 'email',
        source: 'transactional',
        sourceName: 'Password reset',
        group: 'live',
        createdVia: 'api',
        subject: 'Reset your Acme App password',
        body: 'Someone asked to reset your password. The link below works for 30 minutes.',
        cta: 'Reset password',
        daily: 118,
        bounceRate: 0.006,
        openRate: 0.74,
        clickRate: 0.61,
        convClicked: conv(0.09, 0.01, 0.05),
        convNoClick: conv(0.07, 0.01, 0.04),
        prevFactor: 0.98,
    },
    {
        id: 'm-magic',
        name: 'Your sign-in link',
        channel: 'email',
        source: 'transactional',
        sourceName: 'Magic link sign-in',
        group: 'attention',
        createdVia: 'api',
        subject: 'Your sign-in link',
        body: 'Click the button below to sign in to Acme App. The link works once and expires in 15 minutes.',
        cta: 'Sign in',
        daily: 205,
        bounceRate: 0.009,
        openRate: 0.69,
        clickRate: 0.57,
        convClicked: conv(0.12, 0.01, 0.07),
        convNoClick: conv(0.05, 0.004, 0.03),
        prevFactor: 0.94,
        anomaly: {
            kind: 'bounce_spike',
            title: 'Bounce spike',
            detail: 'Bounces jumped from 0.9% to 6.8% in the last 2 days, mostly addresses at one mail provider.',
            lastDays: 2,
        },
    },
    {
        id: 'm-day3',
        name: 'Three tips for day 3',
        channel: 'email',
        source: 'workflow',
        sourceName: 'Onboarding · step 3',
        group: 'attention',
        createdVia: 'web',
        subject: 'Three tips for day 3',
        body: 'You have been with us for three days. These tips help most teams get their first dashboard live.',
        cta: 'Build a dashboard',
        daily: 150,
        bounceRate: 0.008,
        openRate: 0.41,
        clickRate: 0.066,
        convClicked: conv(0.31, 0.03, 0.44),
        convNoClick: conv(0.12, 0.01, 0.1),
        prevFactor: 1.02,
        anomaly: {
            kind: 'click_drop',
            title: 'Click drop-off',
            detail: 'Clicks fell from 6.6% to 1.9% of delivered in the last 3 days. The main button link changed on Monday.',
            lastDays: 3,
        },
    },
    {
        id: 'm-digest',
        name: 'Weekly product digest',
        channel: 'email',
        source: 'broadcast',
        sourceName: 'Weekly product digest',
        group: 'scheduled',
        createdVia: 'mcp',
        subject: 'This week in Acme App',
        body: 'Shared workspaces, faster exports, and three tips from teams like yours.',
        cta: 'Read the digest',
        schedule: 'Next send Monday 09:00 to Active users',
        daily: 4210,
        sendDays: [0, 7, 14, 21, 28, 35, 42, 49, 56, 63, 70, 77, 84],
        bounceRate: 0.011,
        openRate: 0.38,
        clickRate: 0.052,
        convClicked: conv(0.19, 0.04, 0.16),
        convNoClick: conv(0.06, 0.01, 0.05),
        prevFactor: 1.0,
    },
    {
        id: 'm-launch',
        name: 'New: shared workspaces',
        channel: 'email',
        source: 'broadcast',
        sourceName: 'December launch announcement',
        group: 'live',
        createdVia: 'web',
        subject: 'New in Acme App: shared workspaces',
        body: 'You can now invite your team to one shared workspace. Here is how it works in two minutes.',
        cta: 'Try shared workspaces',
        schedule: 'Sent 2 days ago',
        daily: 6800,
        sendDays: [2],
        bounceRate: 0.012,
        openRate: 0.44,
        clickRate: 0.081,
        convClicked: conv(0.28, 0.07, 0.21),
        convNoClick: conv(0.07, 0.01, 0.05),
        prevFactor: 0,
    },
    {
        id: 'm-reengage',
        name: 'We saved your spot',
        channel: 'email',
        source: 'workflow',
        sourceName: 'Re-engage dormant users',
        group: 'paused',
        createdVia: 'web',
        subject: 'We saved your spot',
        body: 'It has been a while. Your projects are still here when you want them.',
        cta: 'Open Acme App',
        daily: 0,
        bounceRate: 0.02,
        openRate: 0.22,
        clickRate: 0.03,
        convClicked: conv(0.14, 0.02, 0.06),
        convNoClick: conv(0.03, 0.0, 0.01),
        prevFactor: 0,
    },
    {
        id: 'm-beta',
        name: 'You’re invited to the beta',
        channel: 'email',
        source: 'broadcast',
        sourceName: 'Beta invite',
        group: 'draft',
        createdVia: 'web',
        subject: 'You’re invited to the Acme App beta',
        body: 'We’re opening offline mode to a small group first. Want in?',
        cta: 'Join the beta',
        schedule: 'Draft, no audience yet',
        daily: 0,
        bounceRate: 0,
        openRate: 0,
        clickRate: 0,
        convClicked: conv(0, 0, 0),
        convNoClick: conv(0, 0, 0),
        prevFactor: 0,
    },
    {
        id: 'p-onboard',
        name: 'Finish setting up your workspace',
        channel: 'push',
        source: 'workflow',
        sourceName: 'Onboarding · push',
        group: 'live',
        createdVia: 'mcp',
        subject: 'Finish setting up your workspace',
        body: 'You’re one step away. Invite a teammate to see shared projects.',
        daily: 180,
        bounceRate: 0,
        openRate: 0.11,
        clickRate: 0.11,
        noDeviceRate: 0.19,
        failedRate: 0.006,
        convClicked: conv(0.52, 0.04, 0.33),
        convNoClick: conv(0.14, 0.01, 0.09),
        prevFactor: 0.78,
    },
    {
        id: 'p-launch',
        name: 'Shared workspaces are here',
        channel: 'push',
        source: 'broadcast',
        sourceName: 'December launch · push',
        group: 'attention',
        createdVia: 'web',
        subject: 'Shared workspaces are here',
        body: 'Bring your team into one workspace. Tap to try it.',
        schedule: 'Sent 2 days ago',
        daily: 5200,
        sendDays: [2],
        bounceRate: 0,
        openRate: 0.064,
        clickRate: 0.064,
        noDeviceRate: 0.41,
        failedRate: 0.012,
        convClicked: conv(0.24, 0.05, 0.18),
        convNoClick: conv(0.05, 0.01, 0.04),
        prevFactor: 0,
        anomaly: {
            kind: 'no_device_jump',
            title: 'No device jump',
            detail: '41% of people had no registered phone, against 18% on earlier pushes. The audience included web-only users.',
            lastDays: 3,
        },
    },
    {
        id: 'p-signin',
        name: 'New sign-in to your account',
        channel: 'push',
        source: 'transactional',
        sourceName: 'Security alert',
        group: 'live',
        createdVia: 'api',
        subject: 'New sign-in to your account',
        body: 'Chrome on macOS just signed in. Not you? Tap to secure your account.',
        daily: 96,
        bounceRate: 0,
        openRate: 0.27,
        clickRate: 0.27,
        noDeviceRate: 0.12,
        failedRate: 0.004,
        convClicked: conv(0.06, 0.01, 0.02),
        convNoClick: conv(0.05, 0.01, 0.02),
        prevFactor: 1.09,
    },
    {
        id: 'p-streak',
        name: 'Your weekly streak',
        channel: 'push',
        source: 'workflow',
        sourceName: 'Habit loop · push',
        group: 'draft',
        createdVia: 'mcp',
        subject: 'You’re on a 3-week streak',
        body: 'Keep it going. Your team checked in every week this month.',
        daily: 0,
        bounceRate: 0,
        openRate: 0,
        clickRate: 0,
        noDeviceRate: 0,
        failedRate: 0,
        convClicked: conv(0, 0, 0),
        convNoClick: conv(0, 0, 0),
        prevFactor: 0,
    },
]

// ---- Deterministic numbers ----

function seeded(seed: string): () => number {
    let h = 1779033703 ^ seed.length
    for (let i = 0; i < seed.length; i++) {
        h = Math.imul(h ^ seed.charCodeAt(i), 3432918353)
        h = (h << 13) | (h >>> 19)
    }
    return () => {
        h = Math.imul(h ^ (h >>> 16), 2246822507)
        h = Math.imul(h ^ (h >>> 13), 3266489909)
        h ^= h >>> 16
        return (h >>> 0) / 4294967296
    }
}

interface BucketSpec {
    count: number
    /** Days each bucket covers. */
    days: number
    label: (indexFromEnd: number) => string
}

export const BUCKETS: Record<Timeframe, BucketSpec> = {
    '24h': { count: 24, days: 1 / 24, label: (i) => dayjs().subtract(i, 'hour').format('HH:00') },
    '7d': { count: 7, days: 1, label: (i) => dayjs().subtract(i, 'day').format('ddd D MMM') },
    '30d': { count: 30, days: 1, label: (i) => dayjs().subtract(i, 'day').format('D MMM') },
    '90d': {
        count: 13,
        days: 7,
        label: (i) =>
            `Week of ${dayjs()
                .subtract(i * 7 + 6, 'day')
                .format('D MMM')}`,
    },
}

export interface FunnelPoint {
    label: string
    sent: number
    delivered: number
    opened: number
    clicked: number
    converted: number
    anomaly?: string
}

export interface MessageStats {
    sent: number
    prevSent: number
    delivered: number
    bounced: number
    noDevice: number
    failed: number
    opened: number
    clicked: number
    visited: number
    converted: number
    /** Of delivered. */
    bounceRate: number
    openRate: number
    clickRate: number
    conversionRate: number
    prevConversionRate: number
    convClicked: number
    convNoClick: number
    series: FunnelPoint[]
}

function sendsInBucket(message: Message, indexFromEnd: number, spec: BucketSpec, rand: () => number): number {
    if (message.daily === 0) {
        return 0
    }
    if (message.sendDays) {
        const startDay = indexFromEnd * spec.days
        const endDay = startDay + spec.days
        const hits = message.sendDays.filter((d) => d >= startDay && d < endDay).length
        if (spec.days < 1) {
            // A broadcast sends its batch in the morning, so the 24h view shows it only if it sent today.
            return message.sendDays.includes(0) && indexFromEnd === 15 ? message.daily : 0
        }
        return hits * message.daily * (0.97 + rand() * 0.06)
    }
    const hourShape = spec.days < 1 ? 0.35 + Math.sin(((24 - indexFromEnd) / 24) * Math.PI) * 1.3 : 1
    return message.daily * spec.days * hourShape * (0.82 + rand() * 0.36)
}

export function messageStats(message: Message, timeframe: Timeframe, goal: GoalEvent): MessageStats {
    const spec = BUCKETS[timeframe]
    const rand = seeded(`${message.id}-${timeframe}`)
    const anomalyDays = message.anomaly?.lastDays ?? 0
    const series: FunnelPoint[] = []
    for (let i = spec.count - 1; i >= 0; i--) {
        const inAnomaly = !!message.anomaly && i * spec.days < anomalyDays
        const sent = Math.round(sendsInBucket(message, i, spec, rand))
        let bounce = message.bounceRate
        let click = message.clickRate
        if (inAnomaly && message.anomaly?.kind === 'bounce_spike') {
            bounce = 0.068
        }
        if (inAnomaly && message.anomaly?.kind === 'click_drop') {
            click = 0.019
        }
        const delivered = message.channel === 'push' ? sent : Math.round(sent * (1 - bounce))
        const opened = Math.round(delivered * message.openRate * (0.93 + rand() * 0.14))
        const clicked = message.channel === 'push' ? opened : Math.round(delivered * click * (0.92 + rand() * 0.16))
        const converted = Math.round(clicked * message.convClicked[goal])
        series.push({
            label: spec.label(i),
            sent,
            delivered,
            opened,
            clicked,
            converted,
            anomaly: inAnomaly && sent > 0 ? message.anomaly?.title : undefined,
        })
    }
    const sum = (key: keyof Omit<FunnelPoint, 'label' | 'anomaly'>): number =>
        series.reduce((total, point) => total + point[key], 0)
    const sent = sum('sent')
    const delivered = sum('delivered')
    const opened = sum('opened')
    const clicked = sum('clicked')
    const converted = sum('converted')
    const noDevice = message.channel === 'push' ? Math.round(sent * (message.noDeviceRate ?? 0)) : 0
    const failed = message.channel === 'push' ? Math.round(sent * (message.failedRate ?? 0)) : 0
    const prevSent = message.sendDays
        ? Math.round(sent * (message.prevFactor || 0))
        : Math.round(sent * message.prevFactor)
    const conversionRate = delivered ? converted / delivered : 0
    return {
        sent,
        prevSent,
        delivered,
        bounced: sent - delivered,
        noDevice,
        failed,
        opened,
        clicked,
        visited: Math.round(clicked * 0.84),
        converted,
        bounceRate: sent ? (sent - delivered) / sent : 0,
        openRate: delivered ? opened / delivered : 0,
        clickRate: delivered ? clicked / delivered : 0,
        conversionRate,
        prevConversionRate: conversionRate * (message.anomaly?.kind === 'click_drop' ? 1.9 : 0.92 + rand() * 0.12),
        convClicked: message.convClicked[goal],
        convNoClick: message.convNoClick[goal],
        series,
    }
}

export function matchesFilters(message: Message, channel: ChannelFilter, source: SourceFilter): boolean {
    return (channel === 'all' || message.channel === channel) && (source === 'all' || message.source === source)
}

export interface ProjectStats {
    series: FunnelPoint[]
    sent: number
    prevSent: number
    delivered: number
    opened: number
    clicked: number
    visited: number
    converted: number
    /** Share of clicks followed by the goal, and of delivered sends with no click. */
    liftClicked: number
    liftNoClick: number
}

export function projectStats(messages: Message[], timeframe: Timeframe, goal: GoalEvent): ProjectStats {
    const all = messages.map((m) => messageStats(m, timeframe, goal))
    const count = BUCKETS[timeframe].count
    const series: FunnelPoint[] = []
    for (let i = 0; i < count; i++) {
        const point: FunnelPoint = { label: '', sent: 0, delivered: 0, opened: 0, clicked: 0, converted: 0 }
        const anomalies: string[] = []
        all.forEach((stats, index) => {
            const p = stats.series[i]
            point.label = p.label
            point.sent += p.sent
            point.delivered += p.delivered
            point.opened += p.opened
            point.clicked += p.clicked
            point.converted += p.converted
            if (p.anomaly) {
                anomalies.push(`${p.anomaly}: ${messages[index].name}`)
            }
        })
        point.anomaly = anomalies.length ? anomalies.join(' · ') : undefined
        series.push(point)
    }
    const total = (key: 'sent' | 'prevSent' | 'delivered' | 'opened' | 'clicked' | 'visited' | 'converted'): number =>
        all.reduce((sum, s) => sum + s[key], 0)
    const clicked = total('clicked')
    const delivered = total('delivered')
    const noClickConverted = all.reduce((sum, s) => sum + (s.delivered - s.clicked) * s.convNoClick, 0)
    return {
        series,
        sent: total('sent'),
        prevSent: total('prevSent'),
        delivered,
        opened: total('opened'),
        clicked,
        visited: total('visited'),
        converted: total('converted'),
        liftClicked: clicked ? total('converted') / clicked : 0,
        liftNoClick: delivered - clicked > 0 ? noClickConverted / (delivered - clicked) : 0,
    }
}

// ---- Senders ----

export const SENDER_HEALTH = {
    status: 'Healthy' as const,
    tier: 'Tier 2',
    dailyLimit: 10000,
    usedToday: 3412,
    tierExplanation: 'Your daily limit goes up after 14 days with bounces under 2% and spam complaints under 0.1%.',
    bounceRate: 0.8,
    rejectRate: 0.3,
    email: [
        { name: 'mail.acme.example', ok: true, detail: 'SPF, DKIM and DMARC pass' },
        { name: 'news.acme.example', ok: true, detail: 'Used by broadcasts' },
    ],
    push: [
        { name: 'iOS (APNs)', ok: true, detail: 'Key uploaded, production' },
        { name: 'Android (FCM)', ok: true, detail: 'Service account connected' },
    ],
    sandboxFrom: 'Acme App <test@sandbox.posthog.example>',
}

// ---- Replay Vision ----

export const REPLAY_THEMES = [
    {
        id: 'goal',
        label: 'Reached the goal in the same session',
        share: 0.39,
        tone: 'highlight' as const,
        examples: ['m-welcome', 'p-onboard'],
    },
    {
        id: 'pricing',
        label: 'Compared plans, then left without upgrading',
        share: 0.24,
        tone: 'muted' as const,
        examples: ['m-trial', 'm-launch'],
    },
    {
        id: 'error',
        label: 'Hit an error on the page the link opened',
        share: 0.15,
        tone: 'warning' as const,
        examples: ['m-day3', 'm-day3'],
    },
    {
        id: 'bounce',
        label: 'Left within 10 seconds',
        share: 0.22,
        tone: 'muted' as const,
        examples: ['p-launch', 'm-digest'],
    },
]

export const SCANNED_SESSIONS: Record<Timeframe, number> = { '24h': 9, '7d': 46, '30d': 171, '90d': 488 }

export interface SessionObservation {
    id: string
    verdict: 'yes' | 'no' | 'partly'
    reasoning: string
    minutesAgo: number
}

export function observationsFor(message: Message, goal: GoalEvent): SessionObservation[] {
    if (message.daily === 0) {
        return []
    }
    const cta = message.cta ?? 'the notification'
    return [
        {
            id: `${message.id}-s1`,
            verdict: 'yes',
            reasoning: `Opened “${cta}”, finished the steps on the page and did ${goal} about two minutes later.`,
            minutesAgo: 42,
        },
        {
            id: `${message.id}-s2`,
            verdict: message.anomaly?.kind === 'click_drop' ? 'no' : 'partly',
            reasoning:
                message.anomaly?.kind === 'click_drop'
                    ? 'The button opened a page that does not exist any more. They clicked twice and left.'
                    : 'Looked around the page the link opened, then went to Settings and stopped.',
            minutesAgo: 190,
        },
        {
            id: `${message.id}-s3`,
            verdict: 'no',
            reasoning: 'Left within 10 seconds without scrolling.',
            minutesAgo: 600,
        },
    ]
}

export const VERDICT: Record<
    SessionObservation['verdict'],
    { label: string; type: 'highlight' | 'muted' | 'warning' }
> = {
    yes: { label: 'Yes', type: 'highlight' },
    partly: { label: 'Partly', type: 'warning' },
    no: { label: 'No', type: 'muted' },
}

// ---- Individual sends (drill-down only) ----

export function sampleSends(message: Message): { id: string; to: string; status: string; minutesAgo: number }[] {
    if (message.daily === 0) {
        return []
    }
    const people = ['jamie@example.com', 'priya@example.org', 'sam@example.net', 'lee@example.com', 'alex@example.org']
    const statuses =
        message.channel === 'push'
            ? ['Opened', 'Sent', 'No device', 'Sent', 'Opened']
            : ['Clicked', 'Delivered', 'Opened', 'Bounced', 'Delivered']
    return people.map((to, i) => ({
        id: `${message.id}-send-${i}`,
        to: message.channel === 'push' ? `${to.split('@')[0]} · iPhone` : to,
        status: statuses[i],
        minutesAgo: 3 + i * 17,
    }))
}

// ---- Code snippets ----

export const MCP_PROMPT =
    'Use the PostHog MCP to create a transactional email called "Password reset" with a reset link variable, then show me the code to send it from my Node backend.'

export const MCP_PUSH_PROMPT =
    'Use the PostHog MCP to create a push notification workflow that sends "Finish setting up your workspace" one hour after user_signed_up if the person has not invited a teammate.'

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

export const LINKS = {
    workflows: urls.workflows(),
    workflowNew: urls.workflowNew(),
    broadcasts: urls.broadcasts(),
    broadcastNew: urls.broadcastNew(),
    transactional: urls.transactional(),
    transactionalNew: urls.transactionalNew(),
    transactionalLog: urls.transactionalLog(),
    senders: urls.workflows('channels'),
    reputation: urls.workflows('reputation'),
    replay: urls.replay(),
    replayVision: urls.replay(),
}

export function editorLink(message: Message): string {
    return message.source === 'workflow'
        ? LINKS.workflows
        : message.source === 'broadcast'
          ? LINKS.broadcasts
          : LINKS.transactional
}

// ---- Formatting ----

export function formatNumber(value: number): string {
    if (value >= 10000) {
        return `${(value / 1000).toFixed(value >= 100000 ? 0 : 1)}k`
    }
    return Math.round(value).toLocaleString('en-US')
}

export function pct(value: number, digits = 1): string {
    return `${(value * 100).toFixed(digits)}%`
}

export function delta(current: number, previous: number): { label: string; tone: 'up' | 'down' | 'flat' | 'new' } {
    if (previous === 0) {
        return current === 0 ? { label: '–', tone: 'flat' } : { label: 'new', tone: 'new' }
    }
    const change = (current - previous) / previous
    if (Math.abs(change) < 0.005) {
        return { label: '0%', tone: 'flat' }
    }
    return { label: `${change > 0 ? '+' : ''}${(change * 100).toFixed(0)}%`, tone: change > 0 ? 'up' : 'down' }
}

/** "2.8×", or a dash when nobody without a click converted, so there is nothing to compare against. */
export function liftX(clicked: number, noClick: number): string {
    return noClick > 0 && clicked > 0 ? `${(clicked / noClick).toFixed(1)}×` : '–'
}

export function liftLabel(clicked: number, noClick: number): string | null {
    if (noClick <= 0 || clicked <= 0) {
        return null
    }
    return `${(clicked / noClick).toFixed(1)}×`
}
