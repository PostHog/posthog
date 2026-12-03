import clsx from 'clsx'

import { IconCode, IconComment, IconCopy, IconExternal, IconSparkles } from '@posthog/icons'
import {
    Button,
    Field,
    InputGroup,
    InputGroupInput,
    Separator,
    Toolbar,
    ToolbarButton,
    ToolbarGroup,
    ToolbarSeparator,
} from '@posthog/quill'

import { IconBold, IconItalic, IconLink } from 'lib/lemon-ui/icons'

import type { FormattingToolbarProps, FormattingToolbarState, TEXT_BLOCK_STYLE_BUTTONS } from './FormattingToolbar'

export function QuillFormattingToolbar({
    placement,
    showInlineActions,
    applyInlineMark,
    copySelection,
    askAIAboutSelection,
    btwAboutSelection,
    askAIDisabledReason,
    startInlineCommentAtSelection,
    lockPosition,
    state,
    styleButtons,
}: FormattingToolbarProps & {
    state: FormattingToolbarState
    styleButtons: typeof TEXT_BLOCK_STYLE_BUTTONS
}): JSX.Element {
    const isLinkActive = state.hasExistingLink || state.isLinkEditorOpen
    const showAskAI = showInlineActions && !!askAIAboutSelection
    const hasExtraActions = !!startInlineCommentAtSelection || showAskAI || !!btwAboutSelection

    return (
        <div
            data-quill
            className={clsx(
                'MarkdownNotebook__format-toolbar',
                `MarkdownNotebook__format-toolbar--${placement}`,
                'flex flex-wrap items-center gap-1 rounded-md border border-border bg-card p-1 text-card-foreground shadow-md'
            )}
            contentEditable={false}
            ref={state.toolbarRef}
            style={state.toolbarStyle}
            onKeyDown={state.onKeyDown}
            onFocusCapture={lockPosition}
            onPointerDownCapture={lockPosition}
            onTouchStartCapture={lockPosition}
            onMouseDown={state.onMouseDown}
        >
            <Toolbar aria-label="Text formatting" aria-keyshortcuts="Alt+F10">
                <ToolbarGroup aria-label="Text style">
                    {styleButtons.map((button) => (
                        <ToolbarButton
                            key={button.label}
                            size={button.icon ? 'icon' : undefined}
                            tooltip={button.label}
                            aria-label={button.label}
                            pressed={state.isStyleButtonActive(button.style)}
                            onClick={() => state.onStyleButtonClick(button.style)}
                        >
                            {button.icon ?? button.content}
                        </ToolbarButton>
                    ))}
                </ToolbarGroup>
                {showInlineActions ? (
                    <>
                        <ToolbarSeparator />
                        <ToolbarGroup>
                            <ToolbarButton
                                size="icon"
                                tooltip="Bold"
                                aria-label="Bold"
                                onClick={() => applyInlineMark('bold')}
                            >
                                <IconBold />
                            </ToolbarButton>
                            <ToolbarButton
                                size="icon"
                                tooltip="Italic"
                                aria-label="Italic"
                                onClick={() => applyInlineMark('italic')}
                            >
                                <IconItalic />
                            </ToolbarButton>
                            <ToolbarButton
                                size="icon"
                                tooltip="Underline"
                                aria-label="Underline"
                                onClick={() => applyInlineMark('underline')}
                            >
                                <span className="font-semibold underline">U</span>
                            </ToolbarButton>
                            <ToolbarButton
                                size="icon"
                                tooltip="Strikethrough"
                                aria-label="Strikethrough"
                                onClick={() => applyInlineMark('strike')}
                            >
                                <span className="font-semibold line-through">S</span>
                            </ToolbarButton>
                            <ToolbarButton
                                size="icon"
                                tooltip="Inline code"
                                aria-label="Inline code"
                                onClick={() => applyInlineMark('code')}
                            >
                                <IconCode />
                            </ToolbarButton>
                            <ToolbarButton
                                size="icon"
                                tooltip="Link"
                                aria-label="Link"
                                pressed={isLinkActive}
                                onClick={state.openLinkEditor}
                            >
                                <IconLink />
                            </ToolbarButton>
                            <ToolbarButton size="icon" tooltip="Copy" aria-label="Copy" onClick={copySelection}>
                                <IconCopy />
                            </ToolbarButton>
                        </ToolbarGroup>
                    </>
                ) : null}
                {hasExtraActions ? (
                    <>
                        <ToolbarSeparator />
                        <ToolbarGroup>
                            {startInlineCommentAtSelection ? (
                                <ToolbarButton
                                    size="icon"
                                    tooltip="Comment"
                                    aria-label="Comment on selection"
                                    onClick={startInlineCommentAtSelection}
                                >
                                    <IconComment />
                                </ToolbarButton>
                            ) : null}
                            {showAskAI ? (
                                <ToolbarButton
                                    size="icon"
                                    tooltip="Ask AI"
                                    aria-label="Ask AI"
                                    disabledReason={askAIDisabledReason}
                                    onClick={askAIAboutSelection}
                                >
                                    <IconSparkles />
                                </ToolbarButton>
                            ) : null}
                            {btwAboutSelection ? (
                                <ToolbarButton
                                    tooltip="Ask a side question"
                                    aria-label="BTW"
                                    data-attr="notebook-btw-selection"
                                    disabledReason={askAIDisabledReason}
                                    onClick={btwAboutSelection}
                                >
                                    <IconSparkles />
                                    BTW
                                </ToolbarButton>
                            ) : null}
                        </ToolbarGroup>
                    </>
                ) : null}
            </Toolbar>
            {showInlineActions && state.isLinkEditorOpen ? (
                <>
                    <Separator orientation="vertical" className="mx-1 h-4 self-center" />
                    <Field orientation="horizontal" className="w-auto" data-format-link-editor>
                        <InputGroup size="sm" className="MarkdownNotebook__format-link-input">
                            <InputGroupInput
                                ref={state.linkInputRef}
                                type="url"
                                placeholder="https://..."
                                aria-label="Link URL"
                                value={state.linkHref}
                                onChange={(event) => state.setLinkHref(event.target.value)}
                                onKeyDown={(event) => {
                                    if (event.key === 'Enter') {
                                        state.submitLinkOnEnter(event)
                                    }
                                }}
                                autoFocus={state.shouldFocusLinkInput}
                            />
                        </InputGroup>
                        {state.hasExistingLink && state.openableLinkHref ? (
                            <Button
                                size="icon"
                                tooltip="Open link in new tab"
                                aria-label="Open link in new tab"
                                onClick={state.openCurrentLink}
                            >
                                <IconExternal />
                            </Button>
                        ) : null}
                        {state.hasExistingLink ? (
                            <Button variant="destructive-outline" onClick={state.removeLink}>
                                Remove
                            </Button>
                        ) : null}
                        <Button
                            variant="primary"
                            onClick={state.setLink}
                            disabledReason={!state.normalizedLinkHref ? 'Enter an http or https URL' : undefined}
                        >
                            {state.hasExistingLink ? 'Update' : 'Set'}
                        </Button>
                    </Field>
                </>
            ) : null}
        </div>
    )
}
