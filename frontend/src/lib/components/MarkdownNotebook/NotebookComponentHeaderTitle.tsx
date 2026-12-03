import { KeyboardEvent, useRef, useState } from 'react'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { QuillNotebookComponentHeaderTitle } from './QuillNotebookComponentHeaderTitle'
import type { NotebookMode } from './types'

export type NotebookComponentHeaderTitleProps = {
    mode: NotebookMode
    isTitleEditable: boolean
    isEditingTitle: boolean
    setIsEditingTitle: (isEditing: boolean) => void
    /** The title the user set, or '' when the block shows its computed title. */
    userTitle: string
    titlePlaceholder: string
    resolvedTitle: string | null
    hasOpenComponentPanel: boolean
    onCommitTitle: (title: string | undefined) => void
    onToggleAllPanels: () => void
}

export type ComponentTitleDraft = {
    inputValue: string
    setDraft: (value: string) => void
    finishEditing: () => void
    onKeyDown: (event: KeyboardEvent<HTMLInputElement>) => void
}

function useComponentTitleDraft({
    userTitle,
    setIsEditingTitle,
    onCommitTitle,
}: Pick<NotebookComponentHeaderTitleProps, 'userTitle' | 'setIsEditingTitle' | 'onCommitTitle'>): ComponentTitleDraft {
    const [titleDraft, setTitleDraft] = useState<string | null>(null)
    // Escape blurs the input, which fires commitTitle synchronously before the titleDraft
    // state update lands — this ref lets commitTitle see the cancel intent in that same tick
    const cancellingTitleRef = useRef(false)

    const commitTitle = (): void => {
        if (cancellingTitleRef.current) {
            cancellingTitleRef.current = false
            return
        }
        if (titleDraft === null) {
            return
        }
        const nextTitle = titleDraft.trim()
        setTitleDraft(null)
        if (nextTitle !== userTitle) {
            onCommitTitle(nextTitle || undefined)
        }
    }

    return {
        inputValue: titleDraft ?? userTitle,
        setDraft: setTitleDraft,
        finishEditing: () => {
            commitTitle()
            setIsEditingTitle(false)
        },
        onKeyDown: (event) => {
            if (event.key === 'Enter') {
                event.preventDefault()
                event.currentTarget.blur()
            } else if (event.key === 'Escape') {
                event.preventDefault()
                cancellingTitleRef.current = true
                setTitleDraft(null)
                event.currentTarget.blur()
            }
        },
    }
}

/** The block's own title beside its type label: editable in edit mode, plain text otherwise. */
export function NotebookComponentHeaderTitle(props: NotebookComponentHeaderTitleProps): JSX.Element | null {
    const quillSurface = useQuillSurface()
    const draft = useComponentTitleDraft(props)

    if (quillSurface) {
        return <QuillNotebookComponentHeaderTitle {...props} draft={draft} />
    }

    const {
        mode,
        isTitleEditable,
        isEditingTitle,
        setIsEditingTitle,
        titlePlaceholder,
        resolvedTitle,
        hasOpenComponentPanel,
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
                value={draft.inputValue}
                placeholder={titlePlaceholder}
                aria-label="Component title"
                spellCheck={false}
                autoFocus
                onChange={(event) => draft.setDraft(event.target.value)}
                onBlur={draft.finishEditing}
                onKeyDown={draft.onKeyDown}
            />
        )
    }

    if (isTitleEditable) {
        return (
            <button
                type="button"
                className="MarkdownNotebook__component-toolbar-title MarkdownNotebook__component-toolbar-title--button"
                title={resolvedTitle ?? titlePlaceholder}
                onClick={() => setIsEditingTitle(true)}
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
