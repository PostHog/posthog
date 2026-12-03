import { Badge, Input, Spinner, Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import { quillBadgeVariant } from 'lib/lemon-ui/LemonTag/quillBadgeVariant'

import { useNotebookNodeTitle } from './useNotebookNodeTitle'

export function QuillNotebookNodeTitle(): JSX.Element {
    const {
        mode,
        isTaskCreate,
        title,
        titlePlaceholder,
        titleStatus,
        onTitleStatusClick,
        cellLabel,
        customTitle,
        cellTitle,
        newValue,
        setNewValue,
        commitEdit,
        onKeyUp,
        startEditing,
    } = useNotebookNodeTitle()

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
            {titleStatus && mode === 'readonly' ? (
                <Badge
                    variant={quillBadgeVariant(titleStatus.type)}
                    className="shrink-0 uppercase"
                    title={titleStatus.tooltip}
                    aria-busy={titleStatus.loading || undefined}
                    render={onTitleStatusClick ? <button type="button" onClick={onTitleStatusClick} /> : undefined}
                >
                    {titleStatus.loading ? <Spinner /> : null}
                    <span>{titleStatus.label}</span>
                </Badge>
            ) : null}
        </>
    )
    const titleText = isTaskCreate ? title : cellTitle
    const className = 'NotebookNodeTitle flex min-w-0 items-center gap-2'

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
