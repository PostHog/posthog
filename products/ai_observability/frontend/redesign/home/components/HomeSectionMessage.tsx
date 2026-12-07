import { ReactNode } from 'react'

export interface HomeSectionMessageProps {
    text?: string
    /** Follows the text, such as an action that resolves the message. */
    children?: ReactNode
}

export function HomeSectionMessage({ text, children }: HomeSectionMessageProps): JSX.Element {
    return (
        <div className="flex min-h-24 flex-col items-center justify-center gap-2 text-center">
            {text ? <span className="text-sm text-secondary">{text}</span> : null}
            {children}
        </div>
    )
}
