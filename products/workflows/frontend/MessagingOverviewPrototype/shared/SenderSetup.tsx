// PROTOTYPE (throwaway): set up senders before the first message. Email works at once from the sandbox
// sender; push needs Apple and Google credentials. Every button here fakes the step.
import { useState } from 'react'

import { IconApple, IconAndroid, IconCheckCircle, IconLetter } from '@posthog/icons'
import { LemonButton, LemonTag } from '@posthog/lemon-ui'

import { MessageChannel, SENDER_HEALTH } from '../prototypeData'
import { DnsChecklist } from './DnsChecklist'

function PushRow({ icon, name, help }: { icon: JSX.Element; name: string; help: string }): JSX.Element {
    const [connected, setConnected] = useState(false)
    return (
        <div className="flex items-center gap-2 rounded border px-2 py-1.5">
            <span className="text-lg text-secondary">{icon}</span>
            <div className="min-w-0 flex-1">
                <div className="text-sm font-medium">{name}</div>
                <div className="text-[11px] text-tertiary">{help}</div>
            </div>
            {connected ? (
                <LemonTag type="success" size="small" icon={<IconCheckCircle />}>
                    Connected
                </LemonTag>
            ) : (
                <LemonButton size="xsmall" type="secondary" onClick={() => setConnected(true)}>
                    Connect
                </LemonButton>
            )}
        </div>
    )
}

export function SenderSetup({ title = 'Senders', only }: { title?: string; only?: MessageChannel }): JSX.Element {
    const [showDns, setShowDns] = useState(false)
    const [verified, setVerified] = useState(false)
    return (
        <section
            className="flex flex-col gap-3 rounded-lg border bg-surface-primary p-4"
            data-attr="messaging-sender-setup"
        >
            <h3 className="m-0 text-sm font-semibold">{title}</h3>
            {only !== 'push' && (
                <div className="flex flex-col gap-2">
                    <div className="text-[11px] font-semibold uppercase tracking-wide text-tertiary">Email</div>
                    <div className="flex items-center gap-2 rounded border px-2 py-1.5">
                        <IconLetter className="text-lg text-secondary" />
                        <div className="min-w-0 flex-1">
                            <div className="truncate text-sm font-medium">
                                {verified ? 'hello@acme-app.example' : SENDER_HEALTH.sandboxFrom}
                            </div>
                            <div className="text-[11px] text-tertiary">
                                {verified
                                    ? 'Your domain is verified. Emails come from your own address.'
                                    : 'Sandbox sender. Sends to your team only, so you can test today.'}
                            </div>
                        </div>
                        <LemonTag type={verified ? 'success' : 'warning'} size="small">
                            {verified ? 'Verified' : 'Sandbox'}
                        </LemonTag>
                    </div>
                    {!verified && (
                        <LemonButton
                            size="small"
                            type="secondary"
                            onClick={() => setShowDns(!showDns)}
                            className="self-start"
                        >
                            {showDns ? 'Hide DNS records' : 'Add your domain'}
                        </LemonButton>
                    )}
                    {showDns && !verified && <DnsChecklist onVerified={() => setVerified(true)} />}
                </div>
            )}
            {only !== 'email' && (
                <div className="flex flex-col gap-2">
                    <div className="text-[11px] font-semibold uppercase tracking-wide text-tertiary">Push</div>
                    <PushRow
                        icon={<IconApple />}
                        name="iOS (APNs)"
                        help="Upload the .p8 key from your Apple developer account."
                    />
                    <PushRow
                        icon={<IconAndroid />}
                        name="Android (FCM)"
                        help="Paste the service account JSON from Firebase."
                    />
                </div>
            )}
        </section>
    )
}
