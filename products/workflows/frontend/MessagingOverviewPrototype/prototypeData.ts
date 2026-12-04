// PROTOTYPE (throwaway, branch prototype/messaging-overview only). Every value here is invented sample data.
// The overview lists messages, never individual sends. A message is one email or push notification (a workflow
// step, a broadcast, or a transactional message) with stats for a timeframe against the one before.
import { dayjs } from 'lib/dayjs'
import { urls } from 'scenes/urls'

export type Timeframe = '24h' | '7d' | '30d' | '90d'
export type MessageChannel = 'email' | 'push'
export type Source = 'workflow' | 'broadcast' | 'transactional'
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
export const GOAL_WINDOWS = [1, 3, 7, 14] as const
export type GoalWindow = (typeof GOAL_WINDOWS)[number]
/** A longer window counts more conversions. Invented curve. */
const WINDOW_FACTOR: Record<GoalWindow, number> = { 1: 0.52, 3: 0.8, 7: 1, 14: 1.13 }

export const GROUPS: { value: MessageGroup; label: string }[] = [
    { value: 'attention', label: 'Needs attention' },
    { value: 'live', label: 'Live' },
    { value: 'scheduled', label: 'Scheduled' },
    { value: 'paused', label: 'Paused' },
    { value: 'draft', label: 'Drafts' },
]

export const STATUS_LABEL: Record<MessageGroup, string> = {
    attention: 'Live',
    live: 'Live',
    scheduled: 'Scheduled',
    paused: 'Paused',
    draft: 'Draft',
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

export function messageStats(
    message: Message,
    timeframe: Timeframe,
    goal: GoalEvent,
    window: GoalWindow = 7
): MessageStats {
    const windowFactor = WINDOW_FACTOR[window]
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
        const converted = Math.round(clicked * message.convClicked[goal] * windowFactor)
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
        convClicked: message.convClicked[goal] * windowFactor,
        convNoClick: message.convNoClick[goal] * windowFactor,
        series,
    }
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

export function projectStats(
    messages: Message[],
    timeframe: Timeframe,
    goal: GoalEvent,
    window: GoalWindow = 7
): ProjectStats {
    const all = messages.map((m) => messageStats(m, timeframe, goal, window))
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

// ---- Channels and health ----

export const EMAIL_LIMIT = {
    tier: 'Tier 2',
    dailyLimit: 10000,
    usedToday: 3412,
    explanation: 'Your daily limit goes up after 14 days with bounces under 2% and spam complaints under 0.1%.',
}

/** Share of sends we stopped before sending, like unsubscribed people or a missing variable. */
const REJECT_RATE: Record<Source, number> = { workflow: 0.002, broadcast: 0.004, transactional: 0.006 }

export interface Health {
    sent: number
    delivered: number
    bounced: number
    noDevice: number
    failed: number
    rejected: number
    bounceRate: number
    rejectRate: number
    /** Share of all project sends that the selected messages make up. */
    share: number
    status: 'healthy' | 'attention'
    reasons: string[]
}

export function healthFor(selected: Message[], timeframe: Timeframe): Health {
    const stats = (list: Message[]): { m: Message; s: MessageStats }[] =>
        list.map((m) => ({ m, s: messageStats(m, timeframe, 'user_activated') }))
    const picked = stats(selected)
    const all = stats(MESSAGES)
    const sum = (rows: { m: Message; s: MessageStats }[], f: (r: { m: Message; s: MessageStats }) => number): number =>
        rows.reduce((t, r) => t + f(r), 0)
    const sent = sum(picked, (r) => r.s.sent)
    const emailSent = sum(
        picked.filter((r) => r.m.channel === 'email'),
        (r) => r.s.sent
    )
    const bounced = sum(picked, (r) => r.s.bounced)
    const noDevice = sum(picked, (r) => r.s.noDevice)
    const failed = sum(picked, (r) => r.s.failed)
    const rejected = Math.round(sum(picked, (r) => r.s.sent * REJECT_RATE[r.m.source]))
    const bounceRate = emailSent ? bounced / emailSent : 0
    const reasons = selected.filter((m) => m.anomaly).map((m) => `${m.anomaly?.title}: ${m.name}`)
    if (bounceRate > 0.02) {
        reasons.unshift('Bounce rate is over 2%')
    }
    return {
        sent,
        delivered: sent - bounced - noDevice - failed,
        bounced,
        noDevice,
        failed,
        rejected,
        bounceRate,
        rejectRate: sent ? rejected / (sent + rejected) : 0,
        share:
            sent /
            Math.max(
                1,
                sum(all, (r) => r.s.sent)
            ),
        status: reasons.length ? 'attention' : 'healthy',
        reasons,
    }
}

export interface EmailDomain {
    domain: string
    usedBy: string
    records: { name: 'SPF' | 'DKIM' | 'DMARC'; ok: boolean }[]
}

export const EMAIL_DOMAINS: EmailDomain[] = [
    {
        domain: 'mail.acme.example',
        usedBy: 'Workflows and transactional emails',
        records: [
            { name: 'SPF', ok: true },
            { name: 'DKIM', ok: true },
            { name: 'DMARC', ok: true },
        ],
    },
    {
        domain: 'news.acme.example',
        usedBy: 'Broadcasts',
        records: [
            { name: 'SPF', ok: true },
            { name: 'DKIM', ok: true },
            { name: 'DMARC', ok: true },
        ],
    },
    {
        domain: 'acme-app.example',
        usedBy: 'Not used yet',
        records: [
            { name: 'SPF', ok: true },
            { name: 'DKIM', ok: false },
            { name: 'DMARC', ok: false },
        ],
    },
]

export const PUSH_CREDENTIALS = [
    { id: 'apns', name: 'iOS (APNs)', detail: 'Auth key uploaded · production · app id com.acme.app', ok: true },
    { id: 'fcm', name: 'Android (FCM)', detail: 'Service account connected · project acme-app-example', ok: true },
]

export const SANDBOX_FROM = 'Acme App <test@sandbox.posthog.example>'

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

// ---- Sent logs (inside the Peek only) ----

export type LogStatus = 'Delivered' | 'Opened' | 'Clicked' | 'Converted' | 'Bounced' | 'No device' | 'Failed' | 'Sent'

export interface SentLog {
    id: string
    recipient: string
    status: LogStatus
    minutesAgo: number
    opened: boolean
    clicked: boolean
    reason?: string
    timeline: { label: string; minutesAfter: number }[]
}

const FIRST_NAMES = ['jamie', 'priya', 'sam', 'lee', 'alex', 'noor', 'kim', 'tomas', 'ada', 'ravi', 'mia', 'ben']
const DOMAINS = ['example.com', 'example.org', 'example.net']
const BOUNCE_REASONS = ['Mailbox does not exist', 'Mailbox full', 'Blocked by the receiving server']
const PUSH_FAIL_REASONS = ['Device token expired', 'App uninstalled']

export function sentLogs(message: Message, goal: GoalEvent): SentLog[] {
    if (message.daily === 0) {
        return []
    }
    const rand = seeded(`${message.id}-logs`)
    const isPush = message.channel === 'push'
    const rows: SentLog[] = []
    for (let i = 0; i < 28; i++) {
        const name = FIRST_NAMES[i % FIRST_NAMES.length]
        const recipient = isPush
            ? `${name}-${100 + i} · ${rand() > 0.45 ? 'iPhone' : 'Android'}`
            : `${name}${i > 11 ? i : ''}@${DOMAINS[i % 3]}`
        const r = rand()
        const bounceRate = message.anomaly?.kind === 'bounce_spike' ? 0.18 : isPush ? 0 : 0.05
        const noDeviceRate = isPush ? (message.noDeviceRate ?? 0.15) : 0
        let status: LogStatus
        if (isPush && r < noDeviceRate) {
            status = 'No device'
        } else if (isPush && r < noDeviceRate + 0.04) {
            status = 'Failed'
        } else if (!isPush && r < bounceRate) {
            status = 'Bounced'
        } else {
            const engaged = rand()
            const click = message.anomaly?.kind === 'click_drop' ? 0.05 : message.clickRate * 1.6
            status =
                engaged < click * 0.45
                    ? 'Converted'
                    : engaged < click
                      ? 'Clicked'
                      : engaged < message.openRate
                        ? 'Opened'
                        : isPush
                          ? 'Sent'
                          : 'Delivered'
        }
        const minutesAgo = Math.round(4 + i * 37 + rand() * 30)
        const timeline = [{ label: isPush ? 'Accepted by Apple or Google' : 'Sent', minutesAfter: 0 }]
        let reason: string | undefined
        if (status === 'Bounced') {
            reason = BOUNCE_REASONS[i % BOUNCE_REASONS.length]
            timeline.push({ label: `Bounced: ${reason}`, minutesAfter: 0 })
        } else if (status === 'No device') {
            reason = 'No registered phone for this person'
            timeline.length = 0
            timeline.push({ label: 'Skipped: no registered phone', minutesAfter: 0 })
        } else if (status === 'Failed') {
            reason = PUSH_FAIL_REASONS[i % PUSH_FAIL_REASONS.length]
            timeline.push({ label: `Failed: ${reason}`, minutesAfter: 0 })
        } else {
            if (!isPush) {
                timeline.push({ label: 'Delivered to inbox', minutesAfter: 0 })
            }
            if (status === 'Opened' || status === 'Clicked' || status === 'Converted') {
                timeline.push({ label: isPush ? 'Tapped the notification' : 'Opened', minutesAfter: 3 })
            }
            if (status === 'Clicked' || status === 'Converted') {
                if (!isPush) {
                    timeline.push({ label: `Clicked “${message.cta ?? 'link'}”`, minutesAfter: 4 })
                }
                timeline.push({ label: 'Visited a page with PostHog installed', minutesAfter: 4 })
            }
            if (status === 'Converted') {
                timeline.push({ label: `Did ${goal}`, minutesAfter: 11 })
            }
        }
        rows.push({
            id: `${message.id}-log-${i}`,
            recipient,
            status,
            minutesAgo,
            opened: status === 'Opened' || status === 'Clicked' || status === 'Converted',
            clicked: status === 'Clicked' || status === 'Converted',
            reason,
            timeline,
        })
    }
    return rows
}

// ---- Workflow flows (Workflow tab in the Peek) ----

export interface FlowStep {
    id: string
    kind: 'trigger' | 'wait' | 'branch' | 'email' | 'push' | 'exit'
    label: string
    detail: string
    /** People who reached this step in the last 7 days. */
    count: number
    current?: boolean
}

const FLOWS: Record<string, FlowStep[]> = {
    'm-welcome': [
        { id: 't', kind: 'trigger', label: 'user_signed_up', detail: 'Starts when someone signs up.', count: 2030 },
        {
            id: 'e1',
            kind: 'email',
            label: 'Welcome to Acme App',
            detail: 'Sends right away.',
            count: 2030,
            current: true,
        },
        { id: 'w1', kind: 'wait', label: 'Wait 2 days', detail: 'Gives people time to try the product.', count: 1984 },
        {
            id: 'b1',
            kind: 'branch',
            label: 'Created a project?',
            detail: 'Yes exits the workflow. No continues to the tips email.',
            count: 1984,
        },
        {
            id: 'e2',
            kind: 'email',
            label: 'Three tips for day 3',
            detail: 'Only people without a project.',
            count: 1050,
        },
        { id: 'x', kind: 'exit', label: 'Exit', detail: 'Everyone leaves here.', count: 1984 },
    ],
    'm-day3': [
        { id: 't', kind: 'trigger', label: 'user_signed_up', detail: 'Starts when someone signs up.', count: 2030 },
        { id: 'e1', kind: 'email', label: 'Welcome to Acme App', detail: 'Sends right away.', count: 2030 },
        { id: 'w1', kind: 'wait', label: 'Wait 2 days', detail: 'Gives people time to try the product.', count: 1984 },
        {
            id: 'b1',
            kind: 'branch',
            label: 'Created a project?',
            detail: 'Yes exits the workflow. No continues to this email.',
            count: 1984,
        },
        {
            id: 'e2',
            kind: 'email',
            label: 'Three tips for day 3',
            detail: 'Only people without a project. The button link changed on Monday.',
            count: 1050,
            current: true,
        },
        { id: 'x', kind: 'exit', label: 'Exit', detail: 'Everyone leaves here.', count: 1984 },
    ],
    'm-trial': [
        { id: 't', kind: 'trigger', label: 'trial_started', detail: 'Starts when a trial begins.', count: 520 },
        { id: 'w1', kind: 'wait', label: 'Wait 11 days', detail: 'Three days before the trial ends.', count: 470 },
        { id: 'b1', kind: 'branch', label: 'Already upgraded?', detail: 'Yes exits. No gets the nudge.', count: 470 },
        {
            id: 'e1',
            kind: 'email',
            label: 'Your trial ends in 3 days',
            detail: 'Only people still on trial.',
            count: 448,
            current: true,
        },
        { id: 'x', kind: 'exit', label: 'Exit', detail: 'Everyone leaves here.', count: 470 },
    ],
    'p-onboard': [
        { id: 't', kind: 'trigger', label: 'user_signed_up', detail: 'Starts when someone signs up.', count: 2030 },
        {
            id: 'w1',
            kind: 'wait',
            label: 'Wait 1 hour',
            detail: 'Lets people finish their first session.',
            count: 2011,
        },
        {
            id: 'b1',
            kind: 'branch',
            label: 'Invited a teammate?',
            detail: 'Yes exits. No gets the push if they have the app.',
            count: 2011,
        },
        {
            id: 'p1',
            kind: 'push',
            label: 'Finish setting up your workspace',
            detail: 'Push to iOS and Android.',
            count: 1260,
            current: true,
        },
        { id: 'x', kind: 'exit', label: 'Exit', detail: 'Everyone leaves here.', count: 2011 },
    ],
}

export function flowFor(message: Message): FlowStep[] {
    return (
        FLOWS[message.id] ?? [
            {
                id: 't',
                kind: 'trigger',
                label: 'Trigger event',
                detail: 'Starts when the trigger event happens.',
                count: 0,
            },
            {
                id: 'c',
                kind: message.channel === 'push' ? 'push' : 'email',
                label: message.name,
                detail: message.group === 'draft' ? 'Draft step, not sending yet.' : 'This message.',
                count: 0,
                current: true,
            },
            { id: 'x', kind: 'exit', label: 'Exit', detail: 'Everyone leaves here.', count: 0 },
        ]
    )
}

// ---- Broadcast audiences (Audience & schedule tab) ----

export function audienceFor(message: Message): {
    cohort: string
    size: number
    excluded: { label: string; count: number }[]
    schedule: { label: string; when: string; done: boolean }[]
} {
    const push = message.channel === 'push'
    const size = message.id === 'm-digest' ? 4380 : message.daily ? Math.round(message.daily * 1.08) : 2600
    return {
        cohort: message.id === 'm-digest' ? 'Active users, last 30 days' : 'Everyone on a paid or trial plan',
        size,
        excluded: [
            { label: 'Unsubscribed from product news', count: Math.round(size * 0.03) },
            ...(push
                ? [{ label: 'No registered phone', count: Math.round(size * (message.noDeviceRate ?? 0.2)) }]
                : [{ label: 'On the suppression list', count: Math.round(size * 0.006) }]),
        ],
        schedule:
            message.id === 'm-digest'
                ? [
                      { label: 'Sent to 4,210 people', when: 'Monday 09:00', done: true },
                      { label: 'Next send', when: 'Monday 09:00, in each person’s time zone', done: false },
                  ]
                : message.group === 'draft'
                  ? [{ label: 'Not scheduled', when: 'Pick an audience first', done: false }]
                  : [{ label: `Sent to ${formatNumber(message.daily)} people`, when: '2 days ago, 10:00', done: true }],
    }
}

// ---- Code sends (Code & trigger tab) ----

export function templateKey(message: Message): string {
    return message.sourceName
        .toLowerCase()
        .replace(/[^a-z0-9]+/g, '-')
        .replace(/(^-|-$)/g, '')
}

export function payloadVariables(message: Message): { name: string; example: string; required: boolean }[] {
    if (message.channel === 'push') {
        return [
            { name: 'device_name', example: 'Chrome on macOS', required: true },
            { name: 'sign_in_city', example: 'Example City', required: false },
        ]
    }
    if (message.id === 'm-reset') {
        return [
            { name: 'reset_url', example: 'https://acme-app.example/reset?token=…', required: true },
            { name: 'first_name', example: 'Jamie', required: false },
        ]
    }
    return [
        { name: 'sign_in_url', example: 'https://acme-app.example/login?code=…', required: true },
        { name: 'expires_in_minutes', example: '15', required: false },
    ]
}

export function rejections(message: Message): { reason: string; count: number; fix: string }[] {
    return [
        {
            reason: 'Recipient unsubscribed',
            count: message.id === 'm-magic' ? 4 : 2,
            fix: 'Transactional emails still send to unsubscribed people only if you mark them as essential.',
        },
        {
            reason: `Missing variable ${payloadVariables(message)[0].name}`,
            count: 3,
            fix: 'Pass every required variable in the send call.',
        },
        { reason: 'Invalid address', count: 1, fix: 'Check the address before you call send.' },
    ]
}

// ---- Code snippets ----

export const MCP_PROMPT =
    'Use the PostHog MCP to create a transactional email called "Password reset" with a reset link variable, then show me the code to send it from my Node backend.'

export const MCP_PUSH_PROMPT =
    'Use the PostHog MCP to create a push notification workflow that sends "Finish setting up your workspace" one hour after user_signed_up if the person has not invited a teammate.'

export function nodeSnippet(message: Message): string {
    return NODE_SNIPPET.replace("'password-reset'", `'${templateKey(message)}'`)
}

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
    channels: urls.workflows('channels'),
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
