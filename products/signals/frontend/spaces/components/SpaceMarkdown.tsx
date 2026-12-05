import { cn } from '@posthog/quill'

import { LemonMarkdown } from 'lib/lemon-ui/LemonMarkdown'

export interface SpaceMarkdownProps {
    markdown: string
    className?: string
    lowKeyHeadings?: boolean
}

const DEFAULT_PROSE_CLASS =
    'text-sm leading-relaxed text-foreground break-words [&>*+*]:mt-3 [&_h1]:mt-6 [&_h1]:text-base [&_h1]:font-semibold [&_h2]:mt-5 [&_h2]:text-sm [&_h2]:font-semibold [&_h3]:mt-4 [&_h3]:text-sm [&_h3]:font-medium [&_li]:my-1 [&_ol]:my-2 [&_ul]:my-2'

// Quill has no markdown primitive yet; LemonMarkdown sits in kernel and stays isolated in this wrapper.
export function SpaceMarkdown({ markdown, className, lowKeyHeadings = false }: SpaceMarkdownProps): JSX.Element {
    return (
        <LemonMarkdown
            className={cn(DEFAULT_PROSE_CLASS, className)}
            disableImages
            lowKeyHeadings={lowKeyHeadings}
            wrapCode
        >
            {markdown}
        </LemonMarkdown>
    )
}
