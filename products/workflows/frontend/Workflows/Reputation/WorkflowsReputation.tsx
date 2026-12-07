import { useActions, useValues } from 'kea'
import { useState } from 'react'

import { IconInfo } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonInput, LemonTag, LemonTagType, Link, Tooltip } from '@posthog/lemon-ui'

import { dayjs } from 'lib/dayjs'
import { LemonProgress } from 'lib/lemon-ui/LemonProgress'
import { humanFriendlyNumber } from 'lib/utils/numbers'
import { pluralize } from 'lib/utils/strings'
import { urls } from 'scenes/urls'

import type {
    AwsTenantReputationApi,
    AwsTenantReputationHealthEnumApi,
    EmailSendingAllowanceApi,
    EmailSendingAllowanceChangeApi,
    EmailSendingRatesApi,
    EmailSendingRecentRatesApi,
    IspSendingHealthApi,
} from 'products/workflows/frontend/generated/api.schemas'

import { EmailMetricsIncidentBanner } from '../../EmailMetricsIncidentBanner'
import { EmailInfrastructureCard } from './EmailInfrastructureCard'
import { RATE_THRESHOLDS, classifyRate, minimumVolumeToClassify } from './emailRateLevels'
import { IspBreakdown } from './IspBreakdown'
import { MetricLabel } from './MetricLabel'
import { FINDING_TYPE_LABELS, WINDOW_TOOLTIP, WORKFLOW_LIMIT, formatRate } from './reputationFormat'
import { WorkflowReputationTable } from './WorkflowReputationTable'
import { workflowsReputationLogic } from './workflowsReputationLogic'

const HEALTH_TAG: Record<AwsTenantReputationHealthEnumApi, { label: string; type: LemonTagType }> = {
    healthy: { label: 'Healthy', type: 'success' },
    warning: { label: 'Warning', type: 'warning' },
    critical: { label: 'Critical', type: 'danger' },
    suspended: { label: 'Suspended', type: 'danger' },
}

function AwsFindings({ aws }: { aws: AwsTenantReputationApi }): JSX.Element | null {
    if (aws.findings.length === 0) {
        return null
    }
    return (
        <div className="mt-4 space-y-2" data-attr="workflows-reputation-aws-findings">
            <div className="text-secondary text-xs font-semibold uppercase">Sending health findings</div>
            {aws.findings.map((finding, index) => (
                <div key={index} className="border rounded p-3 flex gap-3 items-start">
                    <LemonTag type={finding.impact === 'HIGH' ? 'danger' : 'warning'}>
                        {finding.impact === 'HIGH' ? 'High impact' : 'Low impact'}
                    </LemonTag>
                    <div>
                        <div className="font-semibold">
                            {FINDING_TYPE_LABELS[finding.finding_type] ?? finding.finding_type}
                        </div>
                        {finding.description && <div className="text-secondary">{finding.description}</div>}
                    </div>
                </div>
            ))}
        </div>
    )
}

function HighBounceRateNotice({
    bounceRate,
    emailsSent,
}: {
    bounceRate: number
    emailsSent: number
}): JSX.Element | null {
    if (emailsSent < minimumVolumeToClassify('bounce')) {
        return null
    }
    const level = classifyRate(bounceRate, 'bounce')
    if (level === 'healthy') {
        return null
    }
    return (
        <LemonBanner
            type={level === 'high' ? 'warning' : 'info'}
            className="mt-3"
            action={{
                children: 'View suppression list',
                to: urls.workflows('suppression'),
                'data-attr': 'workflows-reputation-high-bounce-suppression-list',
            }}
        >
            Your bounce rate is above {formatRate(RATE_THRESHOLDS.bounce[level])}. This usually means an older list,
            such as addresses of people who have left a company. Mailbox providers count every bounce against your
            sending reputation, even when the email isn't spam. Addresses that hard-bounce are added to your suppression
            list and aren't emailed again. To bring the rate down, send to people who were active recently.
        </LemonBanner>
    )
}

function TeamRatesCard({
    reputation,
    aws,
    isps,
    sharedDomains,
    withheldDomains,
}: {
    reputation: EmailSendingRatesApi | null
    aws: AwsTenantReputationApi | null
    isps: readonly IspSendingHealthApi[]
    sharedDomains: readonly string[]
    withheldDomains: readonly string[]
}): JSX.Element {
    return (
        <div className="border rounded p-4 bg-surface-primary">
            <div className="flex items-center gap-2">
                <h3 className="mb-0">Project email sending health</h3>
                {aws && (
                    <Tooltip title="Based on real mailbox feedback across all of this project's workflow email.">
                        <LemonTag type={HEALTH_TAG[aws.health].type} data-attr="workflows-reputation-health-tag">
                            {HEALTH_TAG[aws.health].label}
                        </LemonTag>
                    </Tooltip>
                )}
            </div>
            {reputation ? (
                <>
                    <div className="flex flex-wrap gap-8 mt-3">
                        <div>
                            <MetricLabel
                                label="Bounce rate"
                                tooltip={`Hard (permanent) bounces divided by emails sent. Transient bounces like a full mailbox are not counted. An address that hard-bounces is added to your suppression list and isn't emailed again. ${WINDOW_TOOLTIP}`}
                            />
                            <div className="text-lg font-semibold">{formatRate(reputation.bounce_rate)}</div>
                        </div>
                        <div>
                            <MetricLabel
                                label="Spam complaint rate"
                                tooltip={`Spam complaints divided by emails sent. ${WINDOW_TOOLTIP}`}
                            />
                            <div className="text-lg font-semibold">{formatRate(reputation.complaint_rate)}</div>
                        </div>
                        <div>
                            <MetricLabel label="Emails sent (last 30 days)" tooltip={WINDOW_TOOLTIP} />
                            <div className="text-lg font-semibold">{humanFriendlyNumber(reputation.emails_sent)}</div>
                        </div>
                    </div>
                    <HighBounceRateNotice bounceRate={reputation.bounce_rate} emailsSent={reputation.emails_sent} />
                </>
            ) : isps.length > 0 ? (
                <div className="text-secondary mt-3">
                    No workflow email in the last 30 days. The breakdown below covers all email sent from your verified
                    domains.
                </div>
            ) : (
                <div className="text-secondary mt-3">
                    No email sending data yet. Rates appear here once your workflows send email.
                </div>
            )}
            {aws && <AwsFindings aws={aws} />}
            <IspBreakdown isps={isps} sharedDomains={sharedDomains} emailsSent={reputation?.emails_sent ?? null} />
            {withheldDomains.length > 0 && (
                <div className="text-secondary text-xs mt-3" data-attr="workflows-reputation-isp-withheld">
                    {withheldDomains.join(', ')} {withheldDomains.length > 1 ? 'are' : 'is'} left out of the provider
                    breakdown. Another project sends from {withheldDomains.length > 1 ? 'them' : 'it'}, and you do not
                    have access to that project.
                </div>
            )}
        </div>
    )
}

function NextAllowance({ allowance }: { allowance: EmailSendingAllowanceApi }): JSX.Element | null {
    const next = allowance.next_tier
    if (next === undefined) {
        // A page newer than the API it talks to, for a moment during a deploy.
        return null
    }
    if (!next) {
        return (
            <div data-attr="workflows-sending-allowance-next">
                <MetricLabel
                    label="Next allowance"
                    tooltip="We check every project once a day and raise its allowance one step when it meets the conditions."
                />
                <div className="text-secondary mt-1">
                    {allowance.tier >= allowance.max_tier
                        ? 'You have the highest allowance.'
                        : 'PostHog set this allowance for your project, so it does not change on its own.'}
                </div>
            </div>
        )
    }
    const waitUntil = dayjs(next.not_before).isAfter(dayjs()) ? dayjs(next.not_before) : null
    return (
        <div data-attr="workflows-sending-allowance-next">
            <MetricLabel
                label="Next allowance"
                tooltip={`We check every project once a day. Your allowance goes up one step when you send at least ${humanFriendlyNumber(next.daily_target)} emails on ${next.days_required} separate days with low bounce and spam complaint rates. It goes down if those rates get too high.`}
            />
            <div className="text-lg font-semibold">{humanFriendlyNumber(next.emails_per_day)} emails a day</div>
            <LemonProgress percent={(next.days_reached / Math.max(next.days_required, 1)) * 100} className="mt-1" />
            <div className="text-xs text-secondary mt-1">
                <span>
                    {`${next.days_reached} of ${next.days_required} days with at least ${humanFriendlyNumber(next.daily_target)} emails`}
                </span>
                {waitUntil && <span>{`, can go up from ${waitUntil.format('MMM D')}`}</span>}
            </div>
        </div>
    )
}

function RecentRateRow({
    label,
    rate,
    limit,
    judged,
}: {
    label: string
    rate: number
    limit: number
    judged: boolean
}): JSX.Element {
    const over = judged && rate > limit
    return (
        <div className="flex items-center justify-between gap-4">
            <span>{label}</span>
            <span className="inline-flex items-center gap-2 tabular-nums">
                <span className={over ? 'font-semibold text-danger' : 'font-semibold'}>{formatRate(rate)}</span>
                {rate > limit && (
                    <span className={over ? 'text-danger' : 'text-secondary'}>
                        {over ? `over the ${formatRate(limit)} limit` : `(limit ${formatRate(limit)})`}
                    </span>
                )}
            </span>
        </div>
    )
}

function RecentRates({ rates, tier }: { rates: EmailSendingRecentRatesApi; tier: number }): JSX.Element {
    const withinLimits = rates.bounces_within_limits && rates.complaints_within_limits
    const lateComplaints = rates.emails_sent === 0 && !rates.complaints_within_limits
    const overButTooFew =
        withinLimits && (rates.bounce_rate > rates.max_bounce_rate || rates.complaint_rate > rates.max_complaint_rate)
    let note: string | null = null
    if (!withinLimits) {
        const cause = lateComplaints
            ? `${pluralize(rates.complaints, 'spam complaint')} about earlier emails`
            : 'Rates over the limit'
        note = `${cause} ${tier > 0 ? 'can lower your allowance.' : 'can keep your allowance from going up.'}`
    } else if (overButTooFew) {
        note = 'Too few emails to judge yet, so this does not lower your allowance.'
    }
    return (
        <div className="space-y-1" data-attr="workflows-sending-allowance-recent-rates">
            <MetricLabel
                label={`Last ${rates.window_days} days`}
                tooltip={`Based on ${pluralize(rates.emails_sent, 'email')}. The daily check can lower your allowance when either rate goes over its limit over the last ${rates.window_days} days: ${formatRate(rates.max_bounce_rate)} for bounces, ${formatRate(rates.max_complaint_rate)} for spam complaints. The rates further down this page cover 30 days, so they can look fine while these do not.`}
            />
            <RecentRateRow
                label="Bounces"
                rate={rates.bounce_rate}
                limit={rates.max_bounce_rate}
                judged={!rates.bounces_within_limits}
            />
            <RecentRateRow
                label="Spam complaints"
                rate={rates.complaint_rate}
                limit={rates.max_complaint_rate}
                judged={!rates.complaints_within_limits}
            />
            {note && <div className="text-xs text-secondary">{note}</div>}
        </div>
    )
}

const ALLOWANCE_CHANGE_REASONS: Record<string, string> = {
    clean_and_used: 'You sent steadily with low bounce and spam complaint rates.',
    trusted_account: 'Your organization is on a paid plan with a clean sending record.',
    inactive: 'No workflow email was sent for 30 days.',
    rates_above_threshold: 'Bounce or spam complaint rates went over the limit.',
    workflow_auto_paused: 'A workflow was paused for high bounce or spam complaint rates.',
    ses_reputation_high: 'Our email provider reported a reputation problem with this project.',
    ses_tenant_paused: 'Our email provider paused sending for this project.',
    staff_suspension: 'PostHog suspended email sending for this project.',
    staff_set: 'Set by PostHog.',
}

function AllowanceChanges({ changes }: { changes: readonly EmailSendingAllowanceChangeApi[] }): JSX.Element | null {
    const [showAll, setShowAll] = useState(false)
    if (!changes?.length) {
        return null
    }
    const earlierCount = changes.length - 1
    return (
        <div className="mt-4 space-y-1" data-attr="workflows-sending-allowance-changes">
            <MetricLabel
                label="Recent changes"
                tooltip="Changes to your daily allowance over the last 90 days, newest first."
            />
            {(showAll ? changes : changes.slice(0, 1)).map((change, index) => (
                <div key={`${change.changed_at}-${index}`} className="flex gap-3">
                    <span className="text-secondary w-14 shrink-0 tabular-nums">
                        {dayjs(change.changed_at).format('MMM D')}
                    </span>
                    <span>
                        <span className="font-semibold">
                            {change.emails_per_day > change.previous_emails_per_day ? 'Up' : 'Down'} to{' '}
                            {humanFriendlyNumber(change.emails_per_day)} a day.
                        </span>{' '}
                        {ALLOWANCE_CHANGE_REASONS[change.reason] ?? ''}
                    </span>
                </div>
            ))}
            {earlierCount > 0 && (
                <LemonButton
                    type="tertiary"
                    size="xsmall"
                    noPadding
                    onClick={() => setShowAll(!showAll)}
                    data-attr="workflows-sending-allowance-changes-toggle-earlier"
                >
                    {showAll ? 'Hide earlier changes' : `Show ${pluralize(earlierCount, 'earlier change')}`}
                </LemonButton>
            )}
        </div>
    )
}

function SendingAllowanceCard({ allowance }: { allowance: EmailSendingAllowanceApi }): JSX.Element {
    const { canRequestSendingTierIncrease } = useValues(workflowsReputationLogic)
    const { requestSendingTierIncrease } = useActions(workflowsReputationLogic)
    const dailyPercent = Math.min(100, (allowance.emails_sent_last_day / allowance.emails_per_day) * 100)
    return (
        <div className="@container border rounded p-4 bg-surface-primary" data-attr="workflows-sending-allowance">
            <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-1">
                    <h3 className="mb-0">Sending allowance</h3>
                    <Tooltip
                        openOnClick
                        title="Every project shares PostHog's sending infrastructure, so new senders start with a small daily allowance that grows with a clean sending record. Emails above the allowance are not dropped, they are sent later."
                    >
                        <button type="button" aria-label="About the sending allowance" className="inline-flex">
                            <IconInfo className="text-secondary text-base" />
                        </button>
                    </Tooltip>
                </div>
                {canRequestSendingTierIncrease && (
                    <Link
                        onClick={() => requestSendingTierIncrease(allowance)}
                        data-attr="workflows-request-sending-tier-increase"
                    >
                        Request a higher allowance
                    </Link>
                )}
            </div>
            <div className={allowance.recent_rates ? 'grid gap-6 mt-3 @2xl:grid-cols-2' : 'mt-3'}>
                <div className="space-y-4">
                    <div className="flex flex-wrap gap-8">
                        <div className="min-w-48">
                            <MetricLabel
                                label="Emails today"
                                tooltip="Emails your workflows sent in the last 24 hours, against your daily allowance."
                            />
                            <div className="text-lg font-semibold">
                                {humanFriendlyNumber(allowance.emails_sent_last_day)} of{' '}
                                {humanFriendlyNumber(allowance.emails_per_day)}
                            </div>
                            <LemonProgress percent={dailyPercent} className="mt-1" />
                        </div>
                        <div>
                            <MetricLabel
                                label="Largest batch audience"
                                tooltip={`The biggest audience your allowance permits for a single batch send.${
                                    allowance.rate_limited_max_batch_audience
                                        ? ` Up to ${humanFriendlyNumber(allowance.rate_limited_max_batch_audience)} with a sending rate limit.`
                                        : ''
                                }`}
                            />
                            <div className="text-lg font-semibold">
                                {humanFriendlyNumber(allowance.max_batch_audience)}
                            </div>
                        </div>
                    </div>
                    <NextAllowance allowance={allowance} />
                </div>
                {allowance.recent_rates && (
                    <div className="@2xl:border-l @2xl:pl-6">
                        <RecentRates rates={allowance.recent_rates} tier={allowance.tier} />
                    </div>
                )}
            </div>
            <AllowanceChanges changes={allowance.recent_changes} />
        </div>
    )
}

export function WorkflowsReputation(): JSX.Element {
    const {
        awsReputation,
        sendingAllowance,
        teamReputation,
        ispSendingHealth,
        ispSharedDomains,
        ispWithheldDomains,
        workflowSnapshots,
        reputationResponseLoading,
        search,
    } = useValues(workflowsReputationLogic)
    const { setSearch } = useActions(workflowsReputationLogic)

    return (
        <div className="@container space-y-4" data-attr="workflows-reputation">
            {awsReputation?.sending_status === 'DISABLED' && (
                <LemonBanner type="error" data-attr="workflows-reputation-disabled-banner">
                    {awsReputation.findings.length > 0
                        ? 'Email sending is paused for this project because of reputation problems. Fix the open findings below, then contact support to get sending re-enabled.'
                        : 'Email sending is paused for this project. Contact support to get sending re-enabled.'}
                </LemonBanner>
            )}
            <LemonBanner type="info" data-attr="workflows-reputation-beta-banner">
                Sending health is shown for transparency: high bounce or spam complaint rates hurt email deliverability.
                We judge and enforce reputation per project.
            </LemonBanner>
            {/* Rates cover a rolling 30 days that ends now. */}
            <EmailMetricsIncidentBanner dateFrom={dayjs().subtract(30, 'day')} />
            <div className="flex flex-col gap-4 @4xl:flex-row @4xl:items-stretch empty:hidden">
                {sendingAllowance?.enforced && (
                    <div className="flex-1 min-w-0">
                        <SendingAllowanceCard allowance={sendingAllowance} />
                    </div>
                )}
                <EmailInfrastructureCard className="@4xl:w-80 @4xl:shrink-0 @4xl:ml-auto" />
            </div>
            {teamReputation || awsReputation || ispSendingHealth.length > 0 || ispWithheldDomains.length > 0 ? (
                <TeamRatesCard
                    reputation={teamReputation}
                    aws={awsReputation}
                    isps={ispSendingHealth}
                    sharedDomains={ispSharedDomains}
                    withheldDomains={ispWithheldDomains}
                />
            ) : (
                !reputationResponseLoading && (
                    <div className="border rounded p-4 text-secondary">
                        No email sending data yet. Rates appear here once your workflows send email.
                    </div>
                )
            )}
            <div className="flex items-center gap-3">
                <LemonInput
                    type="search"
                    placeholder="Search workflows"
                    value={search}
                    onChange={setSearch}
                    className="max-w-80"
                    data-attr="workflows-reputation-search"
                />
                {!search.trim() && workflowSnapshots.length >= WORKFLOW_LIMIT && (
                    <span className="text-secondary text-xs">
                        Showing the {WORKFLOW_LIMIT} workflows with the highest rates. Search to find any other sending
                        workflow.
                    </span>
                )}
            </div>
            <WorkflowReputationTable
                snapshots={workflowSnapshots}
                loading={reputationResponseLoading}
                searching={!!search.trim()}
            />
        </div>
    )
}
