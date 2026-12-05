import './hogChat.scss'

import { type ClipboardEventHandler, type ReactNode, type RefObject, useRef } from 'react'

import { Composer, QuillComposerLayout, QuillComposerSendButton } from 'products/posthog_ai/frontend/api/composer'

export function HogComposerFrame({
    value,
    onChange,
    onSubmit,
    placeholder,
    label = 'Message',
    busy,
    disabledReason,
    hasAttachments,
    submitLabel,
    controls,
    meta,
    actions,
    chips,
    stop,
    sendAttr = 'hogs-send',
    textAreaRef,
    onPaste,
}: {
    value: string
    onChange: (text: string) => void
    onSubmit: () => void
    placeholder: string
    label?: string
    busy?: boolean
    disabledReason?: string
    hasAttachments?: boolean
    submitLabel?: string
    controls?: ReactNode
    meta?: ReactNode
    actions?: ReactNode
    chips?: ReactNode
    stop?: ReactNode
    sendAttr?: string
    textAreaRef?: RefObject<HTMLTextAreaElement>
    onPaste?: ClipboardEventHandler<HTMLTextAreaElement>
}): JSX.Element {
    const group = useRef<HTMLDivElement>(null)
    const internalField = useRef<HTMLTextAreaElement>(null)
    const field = textAreaRef ?? internalField
    return (
        <Composer.Root
            value={value}
            onChange={onChange}
            onSubmit={onSubmit}
            loading={busy}
            disabled={busy}
            hasAttachments={hasAttachments}
            disabledReason={disabledReason}
            textAreaRef={field}
        >
            <QuillComposerLayout
                groupRef={group}
                textAreaRef={field}
                chips={chips}
                controls={controls}
                meta={meta}
                singleRow={!!meta || !!actions}
                field={
                    <Composer.Field>
                        <Composer.Placeholder>{placeholder}</Composer.Placeholder>
                        <Composer.Textarea aria-label={label} onPaste={onPaste} />
                    </Composer.Field>
                }
                send={
                    <span className="HogsComposerActions">
                        {actions}
                        {stop ?? <QuillComposerSendButton data-attr={sendAttr} label={submitLabel} />}
                    </span>
                }
            />
        </Composer.Root>
    )
}
