// PROTOTYPE (throwaway): Variant C with no data. The stream is the onboarding: a test-send composer on top,
// ghosted example rows below, and each test send lands in the stream as a live entry.
import { useState } from 'react'

import { IconBolt, IconCode, IconGlobe, IconMegaphone, IconSend } from '@posthog/icons'
import { LemonButton, LemonInput, LemonModal, LemonSelect, LemonTextArea } from '@posthog/lemon-ui'

import { LINKS, SENDER, SENT_EMAILS, SentEmail, deliverTestEmail, makeTestEmail } from '../prototypeData'
import { DnsChecklist } from '../shared/DnsChecklist'
import { SendFromCodePanel } from '../shared/SendFromCodePanel'
import { EmailInspector } from './EmailInspector'
import { StreamRow } from './StreamRow'

const GHOST_ROWS = SENT_EMAILS.slice(0, 4)

export function FirstSendStream(): JSX.Element {
    const [to, setTo] = useState('you@example.com')
    const [subject, setSubject] = useState('Hello from Acme App')
    const [body, setBody] = useState('This is my first email sent with PostHog.')
    const [sent, setSent] = useState<SentEmail[]>([])
    const [selectedId, setSelectedId] = useState<string | null>(null)
    const [modal, setModal] = useState<'domain' | 'code' | null>(null)

    const send = (): void => {
        const email = makeTestEmail(to, subject)
        setSent((current) => [email, ...current])
        setSelectedId(email.id)
        window.setTimeout(() => {
            setSent((current) => current.map((e) => (e.id === email.id ? deliverTestEmail(e) : e)))
        }, 1500)
    }
    const selected = sent.find((email) => email.id === selectedId) ?? null

    return (
        <div className="flex flex-col gap-3">
            <div>
                <h3 className="m-0 text-base font-semibold">Your first send starts here</h3>
                <p className="m-0 text-sm text-secondary">
                    Every email you send shows up in this stream with what happened to it. Send yourself a test to see
                    how it works.
                </p>
            </div>
            <div className="grid items-start gap-3 @min-[64rem]/main-content:grid-cols-[minmax(0,1fr)_26rem]">
                <div className="flex min-w-0 flex-col gap-3">
                    <section className="flex flex-col gap-2 rounded border bg-surface-primary p-3">
                        <div className="grid gap-2 @min-[40rem]/main-content:grid-cols-2">
                            <LemonSelect
                                size="small"
                                value="sandbox"
                                onChange={() => setModal('domain')}
                                options={[
                                    { value: 'sandbox', label: SENDER.sandboxFrom },
                                    { value: 'domain', label: 'Your own domain (set up first)' },
                                ]}
                            />
                            <LemonInput
                                size="small"
                                value={to}
                                onChange={setTo}
                                placeholder="To"
                                prefix={<span className="text-xs text-secondary">To</span>}
                            />
                        </div>
                        <LemonInput size="small" value={subject} onChange={setSubject} placeholder="Subject" />
                        <LemonTextArea value={body} onChange={setBody} minRows={2} />
                        <div className="flex flex-wrap items-center justify-between gap-2">
                            <span className="text-xs text-secondary">
                                The sandbox sender works right away. Only you can receive its emails.
                            </span>
                            <LemonButton type="primary" size="small" icon={<IconSend />} onClick={send}>
                                Send a test email right now
                            </LemonButton>
                        </div>
                    </section>

                    <div className="flex flex-wrap gap-2">
                        <LemonButton
                            size="small"
                            type="secondary"
                            icon={<IconGlobe />}
                            onClick={() => setModal('domain')}
                        >
                            Custom domain
                        </LemonButton>
                        <LemonButton size="small" type="secondary" icon={<IconMegaphone />} to={LINKS.broadcastNew}>
                            First broadcast
                        </LemonButton>
                        <LemonButton size="small" type="secondary" icon={<IconBolt />} to={LINKS.workflowNew}>
                            First workflow
                        </LemonButton>
                        <LemonButton size="small" type="secondary" icon={<IconCode />} onClick={() => setModal('code')}>
                            Connect via Claude Code / MCP
                        </LemonButton>
                    </div>

                    <div className="overflow-hidden rounded border bg-surface-primary" translate="no">
                        <div className="flex items-center gap-2 border-b px-3 py-1.5 text-xs text-secondary">
                            <span
                                className={`size-2 rounded-full ${sent.length ? 'bg-success' : 'animate-pulse bg-border-bold'}`}
                            />
                            <span>{sent.length ? 'Live' : 'Waiting for your first email'}</span>
                        </div>
                        {sent.map((email) => (
                            <StreamRow
                                key={email.id}
                                email={email}
                                selected={email.id === selectedId}
                                onSelect={() => setSelectedId(email.id)}
                            />
                        ))}
                        {GHOST_ROWS.map((email) => (
                            <StreamRow key={email.id} email={email} selected={false} ghost />
                        ))}
                    </div>
                </div>
                {selected ? (
                    <EmailInspector email={selected} onClose={() => setSelectedId(null)} />
                ) : (
                    <div className="rounded border border-dashed p-6 text-center text-sm text-secondary">
                        Send a test and it opens here: the email as the recipient sees it, and each step from sent to
                        delivered.
                    </div>
                )}
            </div>
            <LemonModal
                isOpen={modal !== null}
                onClose={() => setModal(null)}
                title={modal === 'domain' ? 'Send from your own domain' : 'Connect via Claude Code / MCP'}
                width={560}
            >
                {modal === 'domain' ? <DnsChecklist /> : <SendFromCodePanel />}
            </LemonModal>
        </div>
    )
}
