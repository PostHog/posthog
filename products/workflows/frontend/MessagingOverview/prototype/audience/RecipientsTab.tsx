// PROTOTYPE (throwaway): the people you can message, with their subscription state, the channels that reach them,
// their last email and how they engage. Ported in shape from #110513, on the persons API.
import { useState } from 'react'

import { IconPhone, IconLetter, IconSearch } from '@posthog/icons'
import { LemonInput, LemonTable, LemonTag, LemonTagType, Tooltip } from '@posthog/lemon-ui'

import { dayjs } from 'lib/dayjs'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { ProfilePicture } from 'lib/lemon-ui/ProfilePicture'
import { urls } from 'scenes/urls'

import { Recipient, Subscription, useAudienceData } from './audienceData'

const SUBSCRIPTION: Record<Subscription, { label: string; type: LemonTagType; help: string }> = {
    subscribed: { label: 'Subscribed', type: 'success', help: 'Gets every email they have not opted out of.' },
    opted_out: { label: 'Opted out', type: 'warning', help: 'Opted out of marketing email.' },
    suppressed: { label: 'Suppressed', type: 'danger', help: 'Bounced or complained, so no email is sent.' },
    no_email: { label: 'No email', type: 'muted', help: 'The person has no email property.' },
}

function engagement(recipient: Recipient): { label: string; type: LemonTagType } {
    if (recipient.sent === 0) {
        return { label: 'No emails yet', type: 'muted' }
    }
    if (recipient.clicked > 0) {
        return { label: 'Clicks', type: 'success' }
    }
    if (recipient.opened > 0) {
        return { label: 'Opens', type: 'highlight' }
    }
    return { label: 'Not opening', type: 'warning' }
}

export function RecipientsTab(): JSX.Element {
    const [search, setSearch] = useState('')
    const { recipients, totalPeople, failed } = useAudienceData(search)
    return (
        <div className="flex flex-col gap-3" data-attr="prototype-audience-recipients">
            <div className="flex flex-wrap items-center gap-2">
                <LemonInput
                    type="search"
                    size="small"
                    prefix={<IconSearch />}
                    placeholder="Search people by name, email or ID"
                    value={search}
                    onChange={setSearch}
                    className="w-80"
                    data-attr="prototype-recipients-search"
                />
                <span className="ml-auto text-xs text-tertiary">
                    {totalPeople === null ? '' : `${recipients?.length ?? 0} of ${totalPeople} people shown`} · Email
                    activity from the last 30 days
                </span>
            </div>
            <LemonTable<Recipient>
                dataSource={recipients ?? []}
                loading={recipients === null && !failed}
                rowKey="uuid"
                pagination={{ pageSize: 25 }}
                emptyState={failed ? "Couldn't load people. Try again in a moment." : 'No people match this search.'}
                columns={[
                    {
                        title: 'Person',
                        key: 'person',
                        render: (_, recipient) => {
                            const body = (
                                <>
                                    {/* A name with an @ makes ProfilePicture ask Gravatar about the recipient's address. */}
                                    <ProfilePicture name={recipient.name.split('@')[0]} size="md" />
                                    <span className="flex min-w-0 flex-col leading-tight">
                                        <span className="max-w-64 truncate font-medium">{recipient.name}</span>
                                        {recipient.email && recipient.email !== recipient.name && (
                                            <span className="max-w-64 truncate text-xs text-secondary">
                                                {recipient.email}
                                            </span>
                                        )}
                                    </span>
                                </>
                            )
                            return recipient.uuid.startsWith('log:') ? (
                                <span
                                    className="flex min-w-0 items-center gap-2"
                                    title="No person record for this address"
                                >
                                    {body}
                                </span>
                            ) : (
                                <LinkPrimitive
                                    to={urls.personByUUID(recipient.uuid)}
                                    className="flex min-w-0 items-center gap-2"
                                    data-attr="prototype-recipient-link"
                                >
                                    {body}
                                </LinkPrimitive>
                            )
                        },
                    },
                    {
                        title: 'Subscription',
                        key: 'subscription',
                        render: (_, recipient) => (
                            <Tooltip title={SUBSCRIPTION[recipient.subscription].help}>
                                <LemonTag type={SUBSCRIPTION[recipient.subscription].type}>
                                    {SUBSCRIPTION[recipient.subscription].label}
                                </LemonTag>
                            </Tooltip>
                        ),
                    },
                    {
                        title: 'Reachable on',
                        key: 'channels',
                        render: (_, recipient) =>
                            recipient.channels.length ? (
                                <span className="flex items-center gap-1.5 text-secondary">
                                    {recipient.channels.includes('email') && (
                                        <Tooltip title="Email">
                                            <IconLetter />
                                        </Tooltip>
                                    )}
                                    {recipient.channels.includes('push') && (
                                        <Tooltip title="Push">
                                            <IconPhone />
                                        </Tooltip>
                                    )}
                                </span>
                            ) : (
                                <span className="text-tertiary">Not reachable</span>
                            ),
                    },
                    {
                        title: 'Last email',
                        key: 'last',
                        render: (_, recipient) =>
                            recipient.lastEmail ? (
                                <span className="flex flex-col leading-tight">
                                    <span className="max-w-56 truncate">
                                        {recipient.lastEmail.template_name || 'Email'}
                                    </span>
                                    <span className="text-xs text-secondary">
                                        {dayjs(recipient.lastEmail.created_at).fromNow()}
                                    </span>
                                </span>
                            ) : (
                                <span className="text-tertiary">-</span>
                            ),
                    },
                    {
                        title: 'Engagement',
                        key: 'engagement',
                        render: (_, recipient) => {
                            const value = engagement(recipient)
                            return (
                                <span className="flex items-center gap-2">
                                    <LemonTag type={value.type}>{value.label}</LemonTag>
                                    {recipient.sent > 0 && (
                                        <span className="text-xs tabular-nums text-secondary">
                                            {recipient.opened}/{recipient.sent} opened · {recipient.clicked} clicked
                                        </span>
                                    )}
                                </span>
                            )
                        },
                    },
                ]}
            />
        </div>
    )
}
