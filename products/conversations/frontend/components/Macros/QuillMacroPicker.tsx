import { useActions, useValues } from 'kea'
import { router } from 'kea-router'

import { IconChevronDown } from '@posthog/icons'
import {
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuEmpty,
    DropdownMenuFilterProvider,
    DropdownMenuInput,
    DropdownMenuItem,
    DropdownMenuList,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
    Skeleton,
    ToolbarButton,
} from '@posthog/quill'

import { urls } from 'scenes/urls'

import type { MacroPickerProps } from './MacroPicker'
import { macroPreview } from './renderMacro'
import { supportMacrosLogic } from './supportMacrosLogic'

const MANAGE_MACROS_URL = urls.settings('environment-conversations', 'conversations-macros')

export function QuillMacroPicker({ disabledReason, onInsert }: MacroPickerProps): JSX.Element {
    const { macrosSorted, macrosLoading, macrosLoadFailed } = useValues(supportMacrosLogic)
    const { ensureMacrosLoaded } = useActions(supportMacrosLogic)

    return (
        <DropdownMenuFilterProvider autoHighlight>
            <DropdownMenu
                onOpenChange={(open) => {
                    if (open) {
                        ensureMacrosLoaded()
                    }
                }}
            >
                <DropdownMenuTrigger
                    render={<ToolbarButton disabledReason={disabledReason} data-attr="support-macro-picker" />}
                >
                    Macros
                    <IconChevronDown />
                </DropdownMenuTrigger>
                <DropdownMenuContent side="top" align="start" className="max-w-96">
                    {macrosLoading && macrosSorted.length === 0 ? (
                        <div className="flex flex-col gap-1 p-1" role="status" aria-label="Loading macros">
                            {[0, 1, 2].map((row) => (
                                <Skeleton key={row} className="h-7 w-64" />
                            ))}
                        </div>
                    ) : macrosLoadFailed ? (
                        <DropdownMenuItem onClick={() => ensureMacrosLoaded()} description="Couldn't load macros">
                            Try again
                        </DropdownMenuItem>
                    ) : macrosSorted.length === 0 ? (
                        <DropdownMenuItem disabled description="Create one in Support settings">
                            No macros yet
                        </DropdownMenuItem>
                    ) : (
                        <>
                            <DropdownMenuInput autoFocus placeholder="Search macros" aria-label="Search macros" />
                            <DropdownMenuEmpty>No macros match</DropdownMenuEmpty>
                            <DropdownMenuList className="max-h-80 overflow-y-auto scroll-mask-y-4 scroll-py-4">
                                {macrosSorted.map((macro) => (
                                    <DropdownMenuItem
                                        key={macro.id}
                                        label={[macro.name, macro.shortcut, macro.body].filter(Boolean).join(' ')}
                                        description={macroPreview(macro.body)}
                                        onClick={() => onInsert(macro)}
                                        data-attr="support-macro-insert"
                                    >
                                        <span className="truncate">{macro.name}</span>
                                        {macro.shortcut ? (
                                            <span className="shrink-0 text-xs text-muted-foreground">
                                                /{macro.shortcut}
                                            </span>
                                        ) : null}
                                        {macro.visibility === 'personal' ? (
                                            <span className="shrink-0 text-xs text-muted-foreground">Only you</span>
                                        ) : null}
                                    </DropdownMenuItem>
                                ))}
                            </DropdownMenuList>
                        </>
                    )}
                    <DropdownMenuSeparator />
                    <DropdownMenuItem onClick={() => router.actions.push(MANAGE_MACROS_URL)}>
                        Manage macros
                    </DropdownMenuItem>
                </DropdownMenuContent>
            </DropdownMenu>
        </DropdownMenuFilterProvider>
    )
}
