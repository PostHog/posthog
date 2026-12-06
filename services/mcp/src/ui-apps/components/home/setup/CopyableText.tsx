import { Check, Copy } from 'lucide-react'
import { type ReactNode, useRef, useState } from 'react'

import { Button, Field, Text, Textarea } from '@posthog/quill'

export function CopyableText({
    text,
    label,
    copyLabel,
    rows,
    onCopy,
    action,
}: {
    text: string
    label: string
    copyLabel: string
    rows: number
    onCopy: (copied: boolean) => void
    action?: ReactNode
}): JSX.Element {
    const textRef = useRef<HTMLTextAreaElement>(null)
    const [copyState, setCopyState] = useState<'idle' | 'copied' | 'blocked'>('idle')

    const copy = async (): Promise<void> => {
        let copied = true
        try {
            await navigator.clipboard.writeText(text)
        } catch {
            copied = false
        }
        setCopyState(copied ? 'copied' : 'blocked')
        if (!copied) {
            textRef.current?.focus()
            textRef.current?.select()
        }
        onCopy(copied)
    }

    return (
        <Field>
            <Textarea
                ref={textRef}
                aria-label={label}
                readOnly
                value={text}
                rows={rows}
                onFocus={(event) => event.currentTarget.select()}
                className="resize-none font-mono text-xs"
            />
            <div className="flex flex-wrap items-center gap-2">
                {action}
                <Button variant="outline" onClick={() => void copy()}>
                    {copyState === 'copied' ? <Check /> : <Copy />}
                    {copyState === 'copied' ? 'Copied' : copyLabel}
                </Button>
                {copyState === 'blocked' ? (
                    <Text size="xs" variant="muted" role="status">
                        The browser blocked copying. Copy the selected text with your keyboard.
                    </Text>
                ) : null}
            </div>
        </Field>
    )
}
