import './TapTooltip.css'

import { type ReactNode, useState } from 'react'

import { Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import { DescriptionMarkdown, descriptionText } from './DescriptionMarkdown'

/** A tooltip that a click opens too, because a touch screen has no hover. Long text stops after six lines. */
export function TapTooltip({
    text,
    markdown,
    className,
    children,
}: {
    text: string
    /** Shows `text` as Markdown, and names the trigger with its plain text. */
    markdown?: boolean
    className?: string
    children: ReactNode
}): JSX.Element {
    const [open, setOpen] = useState(false)
    return (
        <Tooltip open={open} onOpenChange={setOpen}>
            <TooltipTrigger
                // A click opens the tooltip and must not close it again.
                closeOnClick={false}
                render={
                    <button
                        type="button"
                        className={className}
                        aria-label={markdown ? descriptionText(text) : text}
                        onClick={() => setOpen(true)}
                    />
                }
            >
                {children}
            </TooltipTrigger>
            <TooltipContent className="TapTooltip__content">
                <div className="TapTooltip__text">{markdown ? <DescriptionMarkdown text={text} /> : text}</div>
            </TooltipContent>
        </Tooltip>
    )
}
