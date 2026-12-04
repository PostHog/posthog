// PROTOTYPE (throwaway): the guided DNS checklist for a custom sending domain. "Check DNS" fakes a lookup.
import { useState } from 'react'

import { IconCheckCircle, IconClock } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { CopyToClipboardInline } from 'lib/components/CopyToClipboard'

import { DNS_RECORDS } from '../prototypeData'

export function DnsChecklist({ onVerified }: { onVerified?: () => void }): JSX.Element {
    const [found, setFound] = useState(0)
    const [checking, setChecking] = useState(false)
    const check = (): void => {
        setChecking(true)
        window.setTimeout(() => {
            const next = Math.min(DNS_RECORDS.length, found + 2)
            setFound(next)
            setChecking(false)
            if (next === DNS_RECORDS.length) {
                onVerified?.()
            }
        }, 700)
    }
    return (
        <div className="flex flex-col gap-2">
            <p className="m-0 text-xs text-secondary">
                Add these records where you manage DNS for <strong>acme-app.example</strong>, then check.
            </p>
            <ol className="m-0 flex list-none flex-col gap-1.5 p-0">
                {DNS_RECORDS.map((record, index) => (
                    <li key={record.purpose} className="flex items-start gap-2 rounded border px-2 py-1.5 text-xs">
                        {index < found ? (
                            <IconCheckCircle className="mt-0.5 shrink-0 text-success" />
                        ) : (
                            <IconClock className="mt-0.5 shrink-0 text-secondary" />
                        )}
                        <div className="min-w-0 flex-1">
                            <div className="font-semibold">
                                {record.purpose} · {record.type}
                                <span className="ml-1 font-normal text-secondary">
                                    {index < found ? 'found' : 'not found yet'}
                                </span>
                            </div>
                            <div className="truncate font-mono text-secondary">{record.name}</div>
                            <CopyToClipboardInline
                                description="record value"
                                explicitValue={record.value}
                                iconSize="xsmall"
                            >
                                <span className="truncate font-mono">{record.value}</span>
                            </CopyToClipboardInline>
                        </div>
                    </li>
                ))}
            </ol>
            <div>
                <LemonButton
                    type="secondary"
                    size="small"
                    loading={checking}
                    onClick={check}
                    disabledReason={found === DNS_RECORDS.length ? 'Your domain is verified' : undefined}
                >
                    {found === DNS_RECORDS.length ? 'Verified' : 'Check DNS'}
                </LemonButton>
            </div>
        </div>
    )
}
