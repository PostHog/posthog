import './hogKnowledge.scss'

import type { ReactNode } from 'react'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import type { HogPermissionGroupApi } from './generated/api.schemas'

export function HogPermissionGroup({
    group,
    action,
    notice,
    children,
}: {
    group: HogPermissionGroupApi
    action?: ReactNode
    notice?: ReactNode
    children: ReactNode
}): JSX.Element {
    const headingId = `hogs-permissions-${group.key}`
    return (
        <section className="HogsPermissionGroup" aria-labelledby={headingId}>
            <header className="HogsPermissionGroup__head">
                <h3 id={headingId} className="HogsKnowledgeLabel">
                    {group.label}
                </h3>
                {group.href && (
                    <LinkPrimitive
                        to={group.href}
                        className="HogsPermissionGroup__link"
                        data-attr="hogs-permissions-manage"
                    >
                        Manage tools
                    </LinkPrimitive>
                )}
                {action}
            </header>
            {notice}
            <div className="HogsKnowledgeList">{children}</div>
        </section>
    )
}
