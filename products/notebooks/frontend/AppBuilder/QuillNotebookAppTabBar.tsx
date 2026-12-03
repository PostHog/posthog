import { IconEllipsis, IconPlus, IconTrash } from '@posthog/icons'
import {
    Button,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuTrigger,
    Field,
    Input,
    Tabs,
    TabsList,
    TabsTrigger,
} from '@posthog/quill'

import type { NotebookAppLayoutApi } from '../generated/api.schemas'
import type { NotebookAppBuilderChrome } from './notebookAppBuilderChrome'

export function QuillNotebookAppTabBar({
    layout,
    selectedTab,
    editing,
    chrome,
    onSelectTab,
    onAddTab,
    onRemoveTab,
    onRenameTab,
}: {
    layout: NotebookAppLayoutApi
    selectedTab: string
    editing: boolean
    chrome: NotebookAppBuilderChrome
    onSelectTab: (tabId: string) => void
    onAddTab: () => void
    onRemoveTab: () => void
    onRenameTab: (title: string) => void
}): JSX.Element {
    return (
        <div className="flex flex-col gap-2">
            <div className="flex flex-wrap items-center gap-2 border-b border-border">
                <Tabs value={selectedTab} onValueChange={(tabId: string) => onSelectTab(tabId)}>
                    <TabsList variant="line" aria-label="App tabs">
                        {layout.tabs.map((tab) => (
                            <TabsTrigger key={tab.id} value={tab.id}>
                                {tab.title}
                            </TabsTrigger>
                        ))}
                    </TabsList>
                </Tabs>
                {editing && (
                    <DropdownMenu>
                        <DropdownMenuTrigger
                            render={<Button size="icon-sm" aria-label="Tab actions" tooltip="Tab actions" />}
                        >
                            <IconEllipsis />
                        </DropdownMenuTrigger>
                        <DropdownMenuContent align="start">
                            <DropdownMenuItem onClick={onAddTab} disabledReason={chrome.addTabDisabledReason}>
                                <IconPlus />
                                Add tab
                            </DropdownMenuItem>
                            <DropdownMenuItem
                                variant="destructive"
                                onClick={onRemoveTab}
                                disabledReason={chrome.removeTabDisabledReason}
                            >
                                <IconTrash />
                                Remove tab
                            </DropdownMenuItem>
                        </DropdownMenuContent>
                    </DropdownMenu>
                )}
            </div>
            {editing && (
                <Field className="max-w-80">
                    <Input
                        size="sm"
                        aria-label="Tab name"
                        value={layout.tabs.find((tab) => tab.id === selectedTab)?.title ?? ''}
                        maxLength={80}
                        onChange={(event) => onRenameTab(event.target.value)}
                    />
                </Field>
            )}
        </div>
    )
}
