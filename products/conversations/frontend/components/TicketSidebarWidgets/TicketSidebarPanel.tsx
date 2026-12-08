import { LemonCollapse } from '@posthog/lemon-ui'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'

import { QuillTicketSidebarPanel } from './QuillTicketSidebarPanel'

export interface TicketSidebarPanelProps {
    title: React.ReactNode
    /** Muted text after the title, such as a count */
    meta?: React.ReactNode
    defaultOpen?: boolean
    onOpenChange?: (open: boolean) => void
    children: React.ReactNode
}

/** One collapsible widget in the ticket sidebar. Under `today-rail-nav` it renders a quill card. */
export function TicketSidebarPanel({
    title,
    meta,
    defaultOpen = false,
    onOpenChange,
    children,
}: TicketSidebarPanelProps): JSX.Element {
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    if (todayRailNav) {
        return (
            <QuillTicketSidebarPanel title={title} meta={meta} defaultOpen={defaultOpen} onOpenChange={onOpenChange}>
                {children}
            </QuillTicketSidebarPanel>
        )
    }
    return (
        <LemonCollapse
            className="bg-surface-primary"
            defaultActiveKey={defaultOpen ? 'panel' : undefined}
            onChange={onOpenChange ? (activeKey) => onOpenChange(activeKey !== null) : undefined}
            panels={[
                {
                    key: 'panel',
                    header: (
                        <span className="flex min-w-0 items-center">
                            {title}
                            {meta ? <span className="text-muted-alt font-normal ml-1">{meta}</span> : null}
                        </span>
                    ),
                    content: children,
                },
            ]}
        />
    )
}
