import { useActions, useValues } from 'kea'
import { Suspense } from 'react'

import { IconMinus, IconPlus, IconX } from '@posthog/icons'
import { Button, CardHeader, Tooltip, TooltipContent, TooltipTrigger, cn } from '@posthog/quill'

import { lazyWithRetry } from 'lib/utils/retryImport'

import { SIDE_PANEL_TABS } from '~/layout/navigation-3000/sidepanel/sidePanelTabs'
import { SidePanelTab } from '~/types'

import { todayAiChatLogic } from './todayAiChatLogic'
import { TodayAiChatTitleMenu } from './TodayAiChatTitleMenu'
import { todayContextPanelLogic } from './todayContextPanelLogic'
import { TodayContextPanelMenu } from './TodayContextPanelMenu'

// Lazy, so the shell doesn't pull the notebooks feature into its bundle. The plain tab label shows until it loads.
const QuillNotebookPanelSwitcher = lazyWithRetry(() =>
    import('scenes/notebooks/NotebookPanel/QuillNotebookPanelSwitcher').then((m) => ({
        default: m.QuillNotebookPanelSwitcher,
    }))
)

interface TodayContextPanelHeaderProps {
    docked: boolean
    /** Starts moving the floating panel. Left out when docked, since a docked panel doesn't move. */
    onDragStart?: (event: React.PointerEvent<HTMLDivElement>) => void
}

function HeaderIconButton({
    label,
    dataAttr,
    onClick,
    children,
}: {
    label: string
    dataAttr: string
    onClick?: () => void
    children: React.ReactNode
}): JSX.Element {
    return (
        <Tooltip>
            <TooltipTrigger
                delay={0}
                render={
                    <Button
                        size="icon"
                        aria-label={label}
                        className="text-muted-foreground hover:text-foreground"
                        onClick={onClick}
                        data-attr={dataAttr}
                    />
                }
            >
                {children}
            </TooltipTrigger>
            <TooltipContent side="bottom">{label}</TooltipContent>
        </Tooltip>
    )
}

export function TodayContextPanelHeader({ docked, onDragStart }: TodayContextPanelHeaderProps): JSX.Element {
    const { activeTab } = useValues(todayContextPanelLogic)
    const { close } = useActions(todayContextPanelLogic)
    const { startNewChat } = useActions(todayAiChatLogic)
    // As tall as the chat's title button, so the header keeps its height across tabs.
    const tabLabel = (
        <span className="flex h-7 min-w-0 items-center px-1.5 font-semibold">
            <span className="truncate">{SIDE_PANEL_TABS[activeTab].label}</span>
        </span>
    )

    return (
        <CardHeader
            className={cn(
                'flex items-center gap-1 border-b border-border py-1.5 ps-1.5 pe-1.5',
                onDragStart && 'cursor-grab touch-none select-none active:cursor-grabbing'
            )}
            onPointerDown={onDragStart}
        >
            {activeTab === SidePanelTab.Max ? (
                <TodayAiChatTitleMenu showChevron={docked} />
            ) : activeTab === SidePanelTab.Notebooks ? (
                <Suspense fallback={tabLabel}>
                    <QuillNotebookPanelSwitcher />
                </Suspense>
            ) : (
                tabLabel
            )}
            <div className="ms-auto flex shrink-0 items-center gap-0.5">
                {activeTab === SidePanelTab.Max && (
                    <HeaderIconButton label="New chat" onClick={startNewChat} dataAttr="today-ai-chat-new">
                        <IconPlus />
                    </HeaderIconButton>
                )}
                {!docked && (
                    <HeaderIconButton label="Minimize" onClick={close} dataAttr="today-context-panel-minimize">
                        <IconMinus />
                    </HeaderIconButton>
                )}
                <TodayContextPanelMenu docked={docked} />
                <HeaderIconButton label="Close" onClick={close} dataAttr="today-context-panel-close">
                    <IconX />
                </HeaderIconButton>
            </div>
        </CardHeader>
    )
}
