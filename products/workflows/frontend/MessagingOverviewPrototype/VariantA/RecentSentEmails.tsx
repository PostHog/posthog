// PROTOTYPE (throwaway): every sent email across workflows, broadcasts and transactional, in one table.
import { useMemo, useState } from 'react'

import { LemonInput, LemonSelect, LemonTable } from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'
import { dayjs } from 'lib/dayjs'

import { SENT_EMAILS, SOURCE_FILTER_OPTIONS, SentEmail, SourceFilter } from '../prototypeData'
import { EmailPreview } from '../shared/EmailPreview'
import { EmailStatusTag } from '../shared/EmailStatusTag'
import { SourceTag } from '../shared/SourceTag'

export function RecentSentEmails(): JSX.Element {
    const [source, setSource] = useState<SourceFilter>('all')
    const [recipient, setRecipient] = useState('')
    const rows = useMemo(
        () =>
            SENT_EMAILS.filter(
                (email) =>
                    (source === 'all' || email.source === source) &&
                    email.recipient.toLowerCase().includes(recipient.trim().toLowerCase())
            ),
        [source, recipient]
    )
    return (
        <section className="flex flex-col gap-2">
            <div className="flex flex-wrap items-center justify-between gap-2">
                <div>
                    <h3 className="m-0 text-base font-semibold">Recent sent emails</h3>
                    <p className="m-0 text-xs text-secondary">
                        Every email from workflows, broadcasts and your code. Click a row to see the email and what
                        happened to it.
                    </p>
                </div>
                <div className="flex flex-wrap gap-2">
                    <LemonInput
                        type="search"
                        size="small"
                        placeholder="Search recipient"
                        value={recipient}
                        onChange={setRecipient}
                    />
                    <LemonSelect<SourceFilter>
                        size="small"
                        value={source}
                        onChange={(value) => setSource(value)}
                        options={SOURCE_FILTER_OPTIONS.map((o) => ({
                            value: o.value,
                            label: o.value === 'all' ? 'All sources' : o.label,
                        }))}
                    />
                </div>
            </div>
            <LemonTable<SentEmail>
                dataSource={rows}
                rowKey="id"
                size="small"
                emptyState="No emails match these filters"
                expandable={{
                    expandedRowRender: (email) => (
                        <div className="p-3">
                            <EmailPreview email={email} />
                        </div>
                    ),
                    rowExpandable: () => true,
                }}
                columns={[
                    {
                        title: 'Recipient',
                        dataIndex: 'recipient',
                        render: (_, email) => <span className="font-medium">{email.recipient}</span>,
                    },
                    { title: 'Subject', dataIndex: 'subject' },
                    {
                        title: 'From',
                        key: 'source',
                        render: (_, email) => (
                            <div className="flex items-center gap-2">
                                <SourceTag source={email.source} />
                                <span className="text-secondary">{email.sourceName}</span>
                            </div>
                        ),
                    },
                    {
                        title: 'Status',
                        key: 'status',
                        render: (_, email) => <EmailStatusTag status={email.status} />,
                    },
                    {
                        title: 'Sent',
                        key: 'sent',
                        align: 'right',
                        render: (_, email) => <TZLabel time={dayjs().subtract(email.minutesAgo, 'minute')} />,
                    },
                ]}
            />
        </section>
    )
}
