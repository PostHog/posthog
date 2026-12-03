import { Badge, Input, Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import { NotebookComponentTitleStatus } from 'lib/components/MarkdownNotebook/NotebookComponentTitleStatus'

import type { NotebookNodeTitleState } from './useNotebookNodeTitle'

export function QuillNotebookNodeTitle({ state }: { state: NotebookNodeTitleState }): JSX.Element {
    const {
        mode,
        isTaskCreate,
        title,
        titlePlaceholder,
        titleStatus,
        cellLabel,
        customTitle,
        cellTitle,
        newValue,
        setNewValue,
        commitEdit,
        onKeyUp,
        startEditing,
    } = state

    if (mode === 'editing') {
        return (
            <Input
                data-quill
                autoFocus
                placeholder={titlePlaceholder}
                className="w-full"
                value={newValue}
                onChange={(e) => setNewValue(e.target.value)}
                onBlur={commitEdit}
                onKeyUp={onKeyUp}
                onFocus={(e) => e.target.select()}
            />
        )
    }

    const label = isTaskCreate ? (
        <>
            <Badge variant="warning">Suggested task</Badge>
            <span className="truncate">{title}</span>
        </>
    ) : cellLabel ? (
        <>
            <span className="font-semibold">{cellLabel}</span>
            {customTitle ? <span className="truncate text-muted-foreground">{customTitle}</span> : null}
        </>
    ) : (
        <>
            <span className="truncate">{title}</span>
            {titleStatus && mode === 'readonly' ? <NotebookComponentTitleStatus status={titleStatus} /> : null}
        </>
    )
    const titleText = isTaskCreate ? title : cellTitle
    const className = 'flex min-w-0 items-center gap-2 overflow-hidden p-1 whitespace-nowrap'

    if (mode === 'readonly') {
        return (
            <span data-quill title={titleText} className={className}>
                {label}
            </span>
        )
    }

    return (
        <Tooltip>
            <TooltipTrigger
                render={
                    <span
                        data-quill
                        title={titleText}
                        className={`${className} rounded-sm hover:bg-fill-hover`}
                        onDoubleClick={startEditing}
                    />
                }
            >
                {label}
            </TooltipTrigger>
            <TooltipContent>Double click to edit title</TooltipContent>
        </Tooltip>
    )
}
