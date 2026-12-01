import DOMPurify from 'dompurify'
import { useMemo } from 'react'

import { cn } from 'lib/utils/css-classes'

const BROADCAST_HTML_SANITIZE_CONFIG = {
    ALLOWED_TAGS: ['a', 'b', 'br', 'code', 'em', 'i', 'li', 'ol', 'p', 's', 'strong', 'u', 'ul'],
    ALLOWED_ATTR: ['href', 'title', 'target', 'rel'],
}

/** Links inherit the surrounding text color, so the same markup reads right in the sidebar card and the Today banner. */
export function BroadcastHtml({ html, className }: { html: string; className?: string }): JSX.Element {
    const sanitized = useMemo(() => DOMPurify.sanitize(html, BROADCAST_HTML_SANITIZE_CONFIG), [html])

    return (
        <div
            className={cn(
                '[&_a]:underline [&_a]:underline-offset-2 [&_ol]:list-decimal [&_ol]:pl-5 [&_p]:mb-1 [&_p:last-child]:mb-0 [&_ul]:list-disc [&_ul]:pl-5',
                className
            )}
            dangerouslySetInnerHTML={{ __html: sanitized }}
        />
    )
}
