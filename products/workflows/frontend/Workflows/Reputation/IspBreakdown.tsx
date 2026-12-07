import { LemonTable, Tooltip } from '@posthog/lemon-ui'

import { humanFriendlyNumber } from 'lib/utils/numbers'

import type { IspSendingHealthApi } from 'products/workflows/frontend/generated/api.schemas'

import { MetricLabel } from './MetricLabel'
import { MissingRate } from './MissingRate'
import { RateCell } from './RateCell'
import { WINDOW_TOOLTIP, formatRate, ispDisplayName } from './reputationFormat'

export function IspBreakdown({
    isps,
    sharedDomains,
    emailsSent,
}: {
    isps: readonly IspSendingHealthApi[]
    sharedDomains: readonly string[]
    /** The card's own total, to reconcile against. Null when the project sent no workflow email. */
    emailsSent: number | null
}): JSX.Element | null {
    // The API returns [] unless the flag and access checks pass on its side, so gating on isps alone
    // keeps one decision. A second client flag check can bucket differently and hide returned rows.
    if (isps.length === 0) {
        return null
    }
    return (
        <div className="mt-4 space-y-2" data-attr="workflows-reputation-isp-breakdown">
            <MetricLabel
                label="By mailbox provider"
                description={
                    sharedDomains.length > 0
                        ? `Counts every email sent from ${sharedDomains.join(', ')}, including email from other projects using ${sharedDomains.length > 1 ? 'those domains' : 'that domain'}.`
                        : undefined
                }
                tooltip={`The project-wide rates above pool every provider together, so a struggling provider can be hidden by the others. This table splits the rates out per provider. A provider that accepts your mail and then files it as spam still reads as healthy here. ${WINDOW_TOOLTIP}`}
            />
            <LemonTable
                dataSource={[...isps]}
                rowKey={(row) => row.isp}
                columns={[
                    {
                        title: 'Provider',
                        key: 'isp',
                        render: (_, row: IspSendingHealthApi) =>
                            row.isp === '__other__' ? (
                                <Tooltip title="Mail to providers this table does not list individually.">
                                    <span className="font-semibold cursor-default">{ispDisplayName(row.isp)}</span>
                                </Tooltip>
                            ) : (
                                <span className="font-semibold">{ispDisplayName(row.isp)}</span>
                            ),
                    },
                    {
                        title: 'Delivery rate',
                        key: 'delivery_rate',
                        align: 'right',
                        render: (_, row: IspSendingHealthApi) =>
                            row.delivery_rate === null ? (
                                <MissingRate reason="unavailable" />
                            ) : (
                                <Tooltip title="Emails this provider accepted, divided by emails sent to it. Accepting a message is not the same as putting it in the inbox: a provider can accept your email and still file it as spam.">
                                    <span className="tabular-nums cursor-default">{formatRate(row.delivery_rate)}</span>
                                </Tooltip>
                            ),
                    },
                    {
                        title: 'Hard bounce rate',
                        key: 'bounce_rate',
                        tooltip:
                            'Permanent rejections: the address does not exist, or the provider refused the mail outright.',
                        align: 'right',
                        render: (_, row: IspSendingHealthApi) =>
                            row.bounce_rate === null ? (
                                <MissingRate reason="unavailable" />
                            ) : (
                                <RateCell rate={row.bounce_rate} kind="bounce" volume={row.emails_sent} />
                            ),
                    },
                    {
                        title: 'Soft bounce rate',
                        key: 'transient_bounce_rate',
                        tooltip:
                            'Temporary rejections the provider may accept on a retry, such as a full mailbox, rate limiting, or a provider holding mail from a sender it does not recognize yet. These are why a delivery rate can fall short without any hard bounces.',
                        align: 'right',
                        render: (_, row: IspSendingHealthApi) =>
                            row.transient_bounce_rate === null ? (
                                <MissingRate reason="unavailable" />
                            ) : (
                                <span className="tabular-nums">{formatRate(row.transient_bounce_rate)}</span>
                            ),
                    },
                    {
                        title: 'Complaint rate',
                        key: 'complaint_rate',
                        align: 'right',
                        render: (_, row: IspSendingHealthApi) =>
                            row.complaint_rate === null ? (
                                <MissingRate
                                    reason={row.unavailable?.includes('complaint') ? 'unavailable' : 'no-rate'}
                                />
                            ) : (
                                <RateCell rate={row.complaint_rate} kind="complaint" volume={row.complaint_base} />
                            ),
                    },
                    {
                        title: 'Emails sent',
                        key: 'emails_sent',
                        align: 'right',
                        render: (_, row: IspSendingHealthApi) => humanFriendlyNumber(row.emails_sent),
                    },
                ]}
            />
            {sharedDomains.length === 0 && <IspCoverage isps={isps} emailsSent={emailsSent} />}
        </div>
    )
}

// The card counts every workflow email sent; the table counts what AWS attributed to the verified
// domains. Different populations, and the table is routinely the smaller one.
//
// Only sound while no domain is shared. A shared domain puts another project's mail in the table
// but not in the card, so the two stop being comparable and the caller withholds this.
function IspCoverage({
    isps,
    emailsSent,
}: {
    isps: readonly IspSendingHealthApi[]
    emailsSent: number | null
}): JSX.Element | null {
    const attributed = isps.reduce((total, isp) => total + isp.emails_sent, 0)
    if (emailsSent === null || attributed >= emailsSent) {
        return null
    }
    return (
        <div className="text-secondary text-xs" data-attr="workflows-reputation-isp-coverage">
            Covers {humanFriendlyNumber(attributed)} of the {humanFriendlyNumber(emailsSent)} emails this project sent.
            The rest went out from a domain this breakdown does not cover, or your email provider has not reported on it
            yet.
        </div>
    )
}
