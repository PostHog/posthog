// PROTOTYPE (throwaway): what the person sees. A rendered email, or a push on a lock screen.
import { IconBell } from '@posthog/icons'

import { Message, SENDER_HEALTH } from '../prototypeData'

function EmailPreview({ message, compact }: { message: Message; compact: boolean }): JSX.Element {
    return (
        <div className="overflow-hidden rounded-lg border bg-surface-primary">
            <div className="border-b bg-surface-secondary px-3 py-2 text-xs">
                <div className="truncate">
                    <span className="text-tertiary">From</span> Acme App &lt;hello@{SENDER_HEALTH.email[0].name}&gt;
                </div>
                <div className="truncate font-semibold">{message.subject}</div>
            </div>
            <div className={`flex flex-col gap-3 bg-white text-[#1d1f27] ${compact ? 'p-4' : 'p-6'}`}>
                <div className="flex items-center gap-2">
                    <div className="flex size-7 items-center justify-center rounded bg-[#1d4aff] text-xs font-bold text-white">
                        A
                    </div>
                    <span className="text-sm font-semibold">Acme App</span>
                </div>
                <div className={`font-bold leading-tight ${compact ? 'text-base' : 'text-xl'}`}>{message.subject}</div>
                <p className="m-0 text-sm leading-relaxed text-[#4b5060]">Hi Jamie,</p>
                <p className="m-0 text-sm leading-relaxed text-[#4b5060]">{message.body}</p>
                {message.cta && (
                    <div>
                        <span className="inline-block rounded-md bg-[#1d4aff] px-4 py-2 text-sm font-semibold text-white">
                            {message.cta}
                        </span>
                    </div>
                )}
                {!compact && (
                    <p className="m-0 border-t border-[#e5e7eb] pt-3 text-[11px] text-[#8a8f9c]">
                        Acme App, 1 Example Street. You got this because you have an Acme App account. Unsubscribe
                    </p>
                )}
            </div>
        </div>
    )
}

function PushPreview({ message, compact }: { message: Message; compact: boolean }): JSX.Element {
    return (
        <div className="flex justify-center">
            <div
                className={`relative flex flex-col items-center overflow-hidden rounded-[2.2rem] border-[6px] border-[#1d1f27] bg-gradient-to-b from-[#3b4a8f] via-[#6b5ba8] to-[#c48fb6] px-3 text-white ${compact ? 'h-72 w-56 pt-8' : 'h-[26rem] w-72 pt-10'}`}
            >
                <div className="text-xs opacity-80">Thursday 4 December</div>
                <div className={`font-light tabular-nums ${compact ? 'text-4xl' : 'text-6xl'}`}>9:41</div>
                <div className="mt-5 w-full rounded-2xl bg-white/80 p-2.5 text-[#1d1f27] shadow-lg backdrop-blur">
                    <div className="mb-1 flex items-center gap-1.5 text-[10px] uppercase tracking-wide text-[#4b5060]">
                        <span className="flex size-4 items-center justify-center rounded bg-[#1d4aff] text-[9px] font-bold text-white">
                            A
                        </span>
                        Acme App
                        <span className="ml-auto normal-case tracking-normal">now</span>
                    </div>
                    <div className="text-[13px] font-semibold leading-tight">{message.subject}</div>
                    <div className="text-[12px] leading-snug text-[#3b3f4a]">{message.body}</div>
                </div>
                <div className="absolute bottom-4 flex items-center gap-1 text-[10px] opacity-70">
                    <IconBell /> Push notification preview
                </div>
            </div>
        </div>
    )
}

export function MessagePreview({ message, compact = false }: { message: Message; compact?: boolean }): JSX.Element {
    return message.channel === 'push' ? (
        <PushPreview message={message} compact={compact} />
    ) : (
        <EmailPreview message={message} compact={compact} />
    )
}
