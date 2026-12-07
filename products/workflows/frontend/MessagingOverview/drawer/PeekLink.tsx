import { useActions } from 'kea'

import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { addProjectIdIfMissing } from 'lib/utils/kea-router'

import { PeekTarget, messagingDrawerLogic, peekUrl } from './messagingDrawerLogic'

/**
 * A real link to the full page, so Cmd, Ctrl, Shift or a middle click opens it the browser's way,
 * while a plain click opens it in the drawer.
 */
export function PeekLink({
    target,
    title,
    className,
    children,
}: {
    target: PeekTarget
    title: string | null
    className?: string
    children: React.ReactNode
}): JSX.Element {
    const { openPeek } = useActions(messagingDrawerLogic)
    return (
        <LinkPrimitive
            to={addProjectIdIfMissing(peekUrl(target))}
            className={className}
            data-row-link
            onClick={(event) => {
                event.stopPropagation()
                if (event.metaKey || event.ctrlKey || event.shiftKey || event.button !== 0) {
                    return
                }
                event.preventDefault()
                openPeek(target, title)
            }}
        >
            {children}
        </LinkPrimitive>
    )
}
