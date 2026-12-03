import { LemonInput, LemonTag, Tooltip } from '@posthog/lemon-ui'

import { Spinner } from 'lib/lemon-ui/Spinner'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { QuillNotebookNodeTitle } from './QuillNotebookNodeTitle'
import { useNotebookNodeTitle } from './useNotebookNodeTitle'

export function NotebookNodeTitle(): JSX.Element {
    const quillSurface = useQuillSurface()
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

    if (quillSurface) {
        return <QuillNotebookNodeTitle />
    }

    const suggestedTaskTitle = (
        <span className="NotebookNodeTitle flex items-center gap-2" title={title}>
            <LemonTag type="warning" size="small">
                Suggested task
            </LemonTag>
            <span className="truncate">{title}</span>
        </span>
    )

    const titleStatusTag = titleStatus ? (
        <LemonTag
            type={titleStatus.type}
            size="small"
            className="uppercase shrink-0"
            icon={titleStatus.loading ? <Spinner textColored /> : undefined}
            disabledReason={titleStatus.loading ? 'Updating status' : undefined}
            title={titleStatus.tooltip}
            onClick={onTitleStatusClick}
        >
            {titleStatus.label}
        </LemonTag>
    ) : null

    const cellTitleDisplay = cellLabel ? (
        <span title={cellTitle} className="NotebookNodeTitle flex items-center gap-2 truncate">
            <span className="font-semibold">{cellLabel}</span>
            {customTitle ? <span className="text-muted truncate">{customTitle}</span> : null}
        </span>
    ) : (
        <span title={title} className="NotebookNodeTitle flex items-center gap-2 min-w-0">
            <span className="truncate">{title}</span>
            {titleStatusTag}
        </span>
    )

    return mode === 'readonly' ? (
        isTaskCreate ? (
            suggestedTaskTitle
        ) : (
            cellTitleDisplay
        )
    ) : mode === 'display' ? (
        <Tooltip title="Double click to edit title">
            {isTaskCreate ? (
                <span
                    title={title}
                    className="NotebookNodeTitle NotebookNodeTitle--editable"
                    onDoubleClick={startEditing}
                >
                    {suggestedTaskTitle}
                </span>
            ) : (
                <span
                    title={cellTitle}
                    className="NotebookNodeTitle NotebookNodeTitle--editable"
                    onDoubleClick={startEditing}
                >
                    {cellLabel ? (
                        <span className="flex items-center gap-2 truncate">
                            <span className="font-semibold">{cellLabel}</span>
                            {customTitle ? <span className="text-muted truncate">{customTitle}</span> : null}
                        </span>
                    ) : (
                        title
                    )}
                </span>
            )}
        </Tooltip>
    ) : (
        <LemonInput
            autoFocus
            placeholder={titlePlaceholder}
            size="small"
            fullWidth
            value={newValue}
            onChange={(e) => setNewValue(e)}
            onBlur={commitEdit}
            onKeyUp={onKeyUp}
            onFocus={(e) => e.target.select()}
        />
    )
}
