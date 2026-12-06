import { Button, Field, Input, Text } from '@posthog/quill'

import type { ComponentTitleDraft, NotebookComponentHeaderTitleProps } from './NotebookComponentHeaderTitle'

export function QuillNotebookComponentHeaderTitle({
    mode,
    isTitleEditable,
    isEditingTitle,
    setIsEditingTitle,
    titlePlaceholder,
    resolvedTitle,
    hasOpenComponentPanel,
    onToggleAllPanels,
    draft,
}: NotebookComponentHeaderTitleProps & { draft: ComponentTitleDraft }): JSX.Element | null {
    if (mode !== 'edit') {
        return resolvedTitle ? (
            <Text size="sm" weight="medium" className="min-w-0 truncate" title={resolvedTitle} render={<span />}>
                {resolvedTitle}
            </Text>
        ) : null
    }

    if (isTitleEditable && isEditingTitle) {
        return (
            <Field className="min-w-0 flex-1">
                <Input
                    size="sm"
                    className="MarkdownNotebook__component-toolbar-title--input"
                    value={draft.inputValue}
                    placeholder={titlePlaceholder}
                    aria-label="Component title"
                    spellCheck={false}
                    autoFocus
                    onChange={(event) => draft.setDraft(event.target.value)}
                    onBlur={draft.finishEditing}
                    onKeyDown={draft.onKeyDown}
                />
            </Field>
        )
    }

    const label = resolvedTitle ?? titlePlaceholder
    return (
        <Button
            className="min-w-0 flex-1 justify-start"
            title={label}
            aria-expanded={isTitleEditable ? undefined : hasOpenComponentPanel}
            onClick={isTitleEditable ? () => setIsEditingTitle(true) : onToggleAllPanels}
        >
            <Text
                size="sm"
                weight="medium"
                variant={resolvedTitle || !isTitleEditable ? 'default' : 'muted'}
                className="truncate"
                render={<span />}
            >
                {label}
            </Text>
        </Button>
    )
}
