// PROTOTYPE (throwaway): the back of the health card. Email domains with their DNS records, and push credentials.
import { useState } from 'react'

import { IconAndroid, IconApple, IconCheckCircle, IconPlus, IconWarning } from '@posthog/icons'
import { LemonButton, LemonTag } from '@posthog/lemon-ui'

import { EMAIL_DOMAINS, PUSH_CREDENTIALS } from '../prototypeData'
import { DnsChecklist } from '../shared/DnsChecklist'

function DomainRow({ domain }: { domain: (typeof EMAIL_DOMAINS)[number] }): JSX.Element {
    const [records, setRecords] = useState(domain.records)
    const [open, setOpen] = useState(false)
    const verified = records.every((r) => r.ok)
    return (
        <li className="flex flex-col gap-1.5 rounded-lg border p-2.5">
            <div className="flex items-center gap-2">
                {verified ? (
                    <IconCheckCircle className="shrink-0 text-success" />
                ) : (
                    <IconWarning className="shrink-0 text-warning" />
                )}
                <div className="min-w-0 flex-1">
                    <div className="truncate text-sm font-medium">{domain.domain}</div>
                    <div className="text-[11px] text-tertiary">
                        {verified ? domain.usedBy : 'Finish DNS setup to send from it'}
                    </div>
                </div>
                <LemonButton size="xsmall" type="secondary" onClick={() => setOpen(!open)}>
                    {verified ? (open ? 'Close' : 'DNS records') : open ? 'Close' : 'Verify DNS'}
                </LemonButton>
            </div>
            <div className="flex gap-1">
                {records.map((r) => (
                    <LemonTag key={r.name} size="small" type={r.ok ? 'success' : 'warning'}>
                        {r.name} {r.ok ? 'pass' : 'missing'}
                    </LemonTag>
                ))}
            </div>
            {open && <DnsChecklist onVerified={() => setRecords(records.map((r) => ({ ...r, ok: true })))} />}
        </li>
    )
}

export function ChannelsView(): JSX.Element {
    return (
        <div className="flex flex-col gap-3" data-attr="messaging-channels-view">
            <div className="flex items-center gap-2">
                <h3 className="m-0 text-sm font-semibold">Channels</h3>
                <LemonButton size="xsmall" type="secondary" icon={<IconPlus />} className="ml-auto">
                    Add channel
                </LemonButton>
            </div>
            <div className="text-[11px] font-semibold uppercase tracking-wide text-tertiary">Email domains</div>
            <ul className="m-0 flex list-none flex-col gap-2 p-0">
                {EMAIL_DOMAINS.map((d) => (
                    <DomainRow key={d.domain} domain={d} />
                ))}
            </ul>
            <div className="text-[11px] font-semibold uppercase tracking-wide text-tertiary">Push</div>
            <ul className="m-0 flex list-none flex-col gap-2 p-0">
                {PUSH_CREDENTIALS.map((c) => (
                    <li key={c.id} className="flex items-center gap-2 rounded-lg border p-2.5">
                        <span className="text-lg text-secondary">
                            {c.id === 'apns' ? <IconApple /> : <IconAndroid />}
                        </span>
                        <div className="min-w-0 flex-1">
                            <div className="text-sm font-medium">{c.name}</div>
                            <div className="truncate text-[11px] text-tertiary">{c.detail}</div>
                        </div>
                        <LemonTag type="success" size="small">
                            Connected
                        </LemonTag>
                        <LemonButton size="xsmall" type="secondary">
                            Manage
                        </LemonButton>
                    </li>
                ))}
            </ul>
        </div>
    )
}
