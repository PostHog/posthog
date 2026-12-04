// PROTOTYPE (throwaway): every sent email and recent run, filterable, with an inspector on the right.
import { useMemo, useState } from 'react'

import { LemonInput, LemonSelect } from '@posthog/lemon-ui'

import { EmailStatus, SENT_EMAILS, SOURCE_FILTER_OPTIONS, STATUS_TAG, SourceFilter } from '../prototypeData'
import { EmailInspector } from './EmailInspector'
import { StreamRow } from './StreamRow'

const SOURCE_NAMES = Array.from(new Set(SENT_EMAILS.map((email) => email.sourceName))).sort()

export function ActivityStream(): JSX.Element {
    const [source, setSource] = useState<SourceFilter>('all')
    const [sourceName, setSourceName] = useState<string | null>(null)
    const [status, setStatus] = useState<EmailStatus | null>(null)
    const [recipient, setRecipient] = useState('')
    const [selectedId, setSelectedId] = useState<string | null>(SENT_EMAILS[0].id)

    const rows = useMemo(
        () =>
            SENT_EMAILS.filter(
                (email) =>
                    (source === 'all' || email.source === source) &&
                    (!sourceName || email.sourceName === sourceName) &&
                    (!status || email.status === status) &&
                    email.recipient.toLowerCase().includes(recipient.trim().toLowerCase())
            ),
        [source, sourceName, status, recipient]
    )
    const selected = rows.find((email) => email.id === selectedId) ?? null

    return (
        <div className="flex flex-col gap-2">
            <div className="flex flex-wrap items-center gap-2">
                <h3 className="m-0 mr-2 text-base font-semibold">All sent emails & recent runs</h3>
                <LemonInput
                    type="search"
                    size="small"
                    placeholder="Recipient"
                    value={recipient}
                    onChange={setRecipient}
                />
                <LemonSelect<SourceFilter>
                    size="small"
                    value={source}
                    onChange={(value) => setSource(value)}
                    options={SOURCE_FILTER_OPTIONS.map((o) => ({
                        value: o.value,
                        label: o.value === 'all' ? 'Any source' : o.label,
                    }))}
                />
                <LemonSelect<string | null>
                    size="small"
                    value={sourceName}
                    onChange={setSourceName}
                    options={[
                        { value: null, label: 'Any workflow or email' },
                        ...SOURCE_NAMES.map((n) => ({ value: n, label: n })),
                    ]}
                />
                <LemonSelect<EmailStatus | null>
                    size="small"
                    value={status}
                    onChange={setStatus}
                    options={[
                        { value: null, label: 'Any status' },
                        ...(Object.keys(STATUS_TAG) as EmailStatus[]).map((s) => ({
                            value: s,
                            label: STATUS_TAG[s].label,
                        })),
                    ]}
                />
            </div>
            <div className="grid items-start gap-3 @min-[64rem]/main-content:grid-cols-[minmax(0,1fr)_26rem]">
                <div className="overflow-hidden rounded border bg-surface-primary" translate="no">
                    {rows.length === 0 ? (
                        <div className="p-6 text-center text-sm text-secondary">No emails match these filters</div>
                    ) : (
                        rows.map((email) => (
                            <StreamRow
                                key={email.id}
                                email={email}
                                selected={email.id === selected?.id}
                                onSelect={() => setSelectedId(email.id)}
                            />
                        ))
                    )}
                </div>
                {selected ? (
                    <EmailInspector email={selected} onClose={() => setSelectedId(null)} />
                ) : (
                    <div className="rounded border border-dashed p-6 text-center text-sm text-secondary">
                        Pick an email to see its content, what happened to it, and links to the person and replay.
                    </div>
                )}
            </div>
        </div>
    )
}
