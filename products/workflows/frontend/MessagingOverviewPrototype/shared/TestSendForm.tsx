// PROTOTYPE (throwaway): a one-click test send from the sandbox sender. The send is faked.
import { useState } from 'react'

import { IconCheckCircle, IconSend } from '@posthog/icons'
import { LemonButton, LemonInput } from '@posthog/lemon-ui'

import { SENDER } from '../prototypeData'

export function TestSendForm({ onDelivered }: { onDelivered?: () => void }): JSX.Element {
    const [to, setTo] = useState('you@example.com')
    const [state, setState] = useState<'idle' | 'sending' | 'delivered'>('idle')
    const send = (): void => {
        setState('sending')
        window.setTimeout(() => {
            setState('delivered')
            onDelivered?.()
        }, 900)
    }
    return (
        <div className="flex flex-col gap-2">
            <div className="text-xs text-secondary">
                From <span className="font-mono">{SENDER.sandboxFrom}</span>, a sandbox sender that works before you set
                up a domain.
            </div>
            <div className="flex flex-wrap gap-2">
                <LemonInput
                    className="min-w-48 flex-1"
                    size="small"
                    value={to}
                    onChange={setTo}
                    placeholder="you@example.com"
                />
                <LemonButton
                    type="primary"
                    size="small"
                    icon={<IconSend />}
                    loading={state === 'sending'}
                    onClick={send}
                >
                    Send test email
                </LemonButton>
            </div>
            {state === 'delivered' && (
                <div className="flex items-center gap-1 text-xs text-success">
                    <IconCheckCircle />
                    <span>Delivered to {to}. Check your inbox.</span>
                </div>
            )}
        </div>
    )
}
