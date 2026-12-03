import { KeyboardEvent } from 'react'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { QuillNotebookComponentHeaderTitle } from './QuillNotebookComponentHeaderTitle'
import type { NotebookMode } from './types'

export type NotebookComponentHeaderTitleProps = {
    mode: NotebookMode
    isTitleEditable: boolean
    isEditingTitle: boolean
    titleInputValue: string
    titlePlaceholder: string
    resolvedTitle: string | null
    hasOpenComponentPanel: boolean
    onStartEditing: () => void
    onDraftChange: (value: string) => void
    onFinishEditing: () => void
    onTitleKeyDown: (event: KeyboardEvent<HTMLInputElement>) => void
    onToggleAllPanels: () => void
}

/** The block's own title beside its type label: editable in edit mode, plain text otherwise. */
export function NotebookComponentHeaderTitle(props: NotebookComponentHeaderTitleProps): JSX.Element | null {
    const quillSurface = useQuillSurface()
    if (quillSurface) {
        return <QuillNotebookComponentHeaderTitle {...props} />
    }

    const {
        mode,
        isTitleEditable,
        isEditingTitle,
        titleInputValue,
        titlePlaceholder,
        resolvedTitle,
        hasOpenComponentPanel,
        onStartEditing,
        onDraftChange,
        onFinishEditing,
        onTitleKeyDown,
        onToggleAllPanels,
    } = props

    if (mode !== 'edit') {
        return resolvedTitle ? (
            <div className="MarkdownNotebook__component-toolbar-title" title={resolvedTitle}>
                {resolvedTitle}
            </div>
        ) : null
    }

    if (isTitleEditable && isEditingTitle) {
        return (
            <input
                className="MarkdownNotebook__component-toolbar-title MarkdownNotebook__component-toolbar-title--input"
                value={titleInputValue}
                placeholder={titlePlaceholder}
                aria-label="Component title"
                spellCheck={false}
                autoFocus
                onChange={(event) => onDraftChange(event.target.value)}
                onBlur={onFinishEditing}
                onKeyDown={onTitleKeyDown}
            />
        )
    }

    if (isTitleEditable) {
        return (
            <button
                type="button"
                className="MarkdownNotebook__component-toolbar-title MarkdownNotebook__component-toolbar-title--button"
                title={resolvedTitle ?? titlePlaceholder}
                onClick={onStartEditing}
            >
                {resolvedTitle ?? (
                    <span className="MarkdownNotebook__component-toolbar-title-placeholder">{titlePlaceholder}</span>
                )}
            </button>
        )
    }

    return (
        <button
            type="button"
            className="MarkdownNotebook__component-toolbar-title MarkdownNotebook__component-toolbar-title--button"
            title={resolvedTitle ?? titlePlaceholder}
            aria-expanded={hasOpenComponentPanel}
            onClick={onToggleAllPanels}
        >
            {resolvedTitle ?? titlePlaceholder}
        </button>
    )
}
