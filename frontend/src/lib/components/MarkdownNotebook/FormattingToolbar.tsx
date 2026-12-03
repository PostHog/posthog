import clsx from 'clsx'
import {
    KeyboardEvent as ReactKeyboardEvent,
    MouseEvent as ReactMouseEvent,
    type CSSProperties,
    type MutableRefObject,
    useEffect,
    useLayoutEffect,
    useRef,
    useState,
} from 'react'

import { IconCode, IconComment, IconCopy, IconExternal, IconQuote, IconSparkles } from '@posthog/icons'
import { LemonButton, LemonInput } from '@posthog/lemon-ui'

import { IconBold, IconItalic, IconLink } from 'lib/lemon-ui/icons'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import {
    FloatingToolbarCodeRange,
    FloatingToolbarListItemRange,
    FloatingToolbarState,
    FloatingToolbarTextRange,
    TextBlockStyle,
} from './editorTypes'
import { getSelectedLinkHref } from './inlineContent'
import { sanitizeNotebookLinkHref } from './markdown'
import { QuillFormattingToolbar } from './QuillFormattingToolbar'
import { NotebookInlineMark, NotebookTextBlockNode } from './types'

export const TEXT_BLOCK_STYLE_BUTTONS: {
    style: TextBlockStyle
    label: string
    content?: string
    icon?: JSX.Element
}[] = [
    { style: 'paragraph', label: 'Text', content: 'Text' },
    { style: 1, label: 'Heading 1', content: 'H1' },
    { style: 2, label: 'Heading 2', content: 'H2' },
    { style: 3, label: 'Heading 3', content: 'H3' },
    { style: 'blockquote', label: 'Blockquote', icon: <IconQuote /> },
    { style: 'code', label: 'Code', icon: <IconCode /> },
]

export type FormattingToolbarProps = {
    selectedBlockStyle: TextBlockStyle | null
    /** Whether every selected block sits inside a blockquote — orthogonal to the text style. */
    selectedBlockQuoted: boolean
    placement: 'above' | 'below'
    top: number
    left: number
    showInlineActions: boolean
    applyInlineMark: (markType: NotebookInlineMark['type']) => void
    applyInlineLink: (href: string | null) => void
    currentLinkHref: string | null
    initialLinkEditorOpen: boolean
    setBlockStyle: (style: TextBlockStyle) => void
    copySelection: () => void
    askAIAboutSelection?: () => void
    btwAboutSelection?: () => void
    askAIDisabledReason?: string
    startInlineCommentAtSelection?: () => void
    lockPosition: () => void
    /** Moves focus back into the editor (Escape while the toolbar holds focus). */
    returnFocusToEditor?: () => void
}

export type FormattingToolbarState = {
    toolbarRef: MutableRefObject<HTMLDivElement | null>
    linkInputRef: MutableRefObject<HTMLInputElement | null>
    toolbarStyle: CSSProperties
    isLinkEditorOpen: boolean
    shouldFocusLinkInput: boolean
    linkHref: string
    setLinkHref: (href: string) => void
    normalizedLinkHref: string | null
    hasExistingLink: boolean
    /** The current link's href when it is safe to open, else null. */
    openableLinkHref: string | null
    isStyleButtonActive: (style: TextBlockStyle) => boolean
    onStyleButtonClick: (style: TextBlockStyle) => void
    openLinkEditor: () => void
    openCurrentLink: () => void
    setLink: () => void
    removeLink: () => void
    submitLinkOnEnter: (event: ReactKeyboardEvent<HTMLInputElement>) => void
    onKeyDown: (event: ReactKeyboardEvent<HTMLDivElement>) => void
    onMouseDown: (event: ReactMouseEvent<HTMLDivElement>) => void
}

const LINK_EDITOR_SELECTOR = '[data-format-link-editor]'

function isInLinkEditor(target: EventTarget): boolean {
    return target instanceof HTMLElement && !!target.closest(LINK_EDITOR_SELECTOR)
}

function useFormattingToolbarState(
    {
        selectedBlockStyle,
        selectedBlockQuoted,
        placement,
        top,
        left,
        showInlineActions,
        applyInlineLink,
        currentLinkHref,
        initialLinkEditorOpen,
        setBlockStyle,
        lockPosition,
        returnFocusToEditor,
    }: FormattingToolbarProps,
    { rovingFocus }: { rovingFocus: boolean }
): FormattingToolbarState {
    const [isLinkEditorOpen, setIsLinkEditorOpen] = useState(initialLinkEditorOpen || !!currentLinkHref)
    const [shouldFocusLinkInput, setShouldFocusLinkInput] = useState(initialLinkEditorOpen)
    const [linkHref, setLinkHref] = useState(currentLinkHref ?? '')
    const toolbarRef = useRef<HTMLDivElement | null>(null)
    const linkInputRef = useRef<HTMLInputElement | null>(null)
    const [boundsShift, setBoundsShift] = useState({ x: 0, y: 0 })

    // The anchor point only clamps the toolbar's center to the viewport, so the rendered toolbar
    // (translated -50% horizontally, and -100% when placed above) can still poke past the edges.
    // Measure the real box and shift it back inside.
    useLayoutEffect(() => {
        const element = toolbarRef.current
        if (!element) {
            return
        }

        const rect = element.getBoundingClientRect()
        if (!rect.width && !rect.height) {
            return
        }

        const margin = 8
        const baseLeft = rect.left - boundsShift.x
        const baseTop = rect.top - boundsShift.y
        let x = 0
        if (baseLeft + rect.width > window.innerWidth - margin) {
            x = window.innerWidth - margin - rect.width - baseLeft
        }
        if (baseLeft + x < margin) {
            x = margin - baseLeft
        }
        let y = 0
        if (baseTop + rect.height > window.innerHeight - margin) {
            y = window.innerHeight - margin - rect.height - baseTop
        }
        if (baseTop + y < margin) {
            y = margin - baseTop
        }

        x = Math.round(x)
        y = Math.round(y)
        if (x !== boundsShift.x || y !== boundsShift.y) {
            setBoundsShift({ x, y })
        }
    }, [top, left, placement, isLinkEditorOpen, showInlineActions, boundsShift])

    // Selecting linked text opens the URL editor right away (no extra click), but without
    // stealing focus from the selection: the input only autofocuses on an explicit open.
    useEffect(() => {
        if (initialLinkEditorOpen || currentLinkHref) {
            setLinkHref(currentLinkHref ?? '')
            setIsLinkEditorOpen(true)
            if (initialLinkEditorOpen) {
                setShouldFocusLinkInput(true)
            }
            return
        }

        setIsLinkEditorOpen(false)
        setShouldFocusLinkInput(false)
        setLinkHref('')
    }, [currentLinkHref, initialLinkEditorOpen])

    const normalizedLinkHref = sanitizeNotebookLinkHref(linkHref)

    const setLink = (): void => {
        if (!normalizedLinkHref) {
            return
        }

        applyInlineLink(normalizedLinkHref)
        setIsLinkEditorOpen(false)
    }

    // Quote membership is orthogonal to the text style, so a quoted heading lights up both its
    // heading button and the quote button. The quote button always dispatches 'blockquote' — the
    // editor toggles membership based on the selection's current state.
    const isStyleButtonActive = (style: TextBlockStyle): boolean =>
        style === 'blockquote' ? selectedBlockQuoted : selectedBlockStyle === style

    const moveRovingFocus = (event: ReactKeyboardEvent<HTMLDivElement>): void => {
        if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) {
            return
        }

        const toolbarElement = toolbarRef.current
        if (!toolbarElement) {
            return
        }

        const buttons = Array.from(toolbarElement.querySelectorAll<HTMLButtonElement>('button:not([disabled])'))
        if (!buttons.length) {
            return
        }

        const activeIndex = buttons.findIndex((button) => button === window.document.activeElement)
        if (activeIndex === -1) {
            return
        }

        event.preventDefault()
        event.stopPropagation()
        const nextIndex =
            event.key === 'Home'
                ? 0
                : event.key === 'End'
                  ? buttons.length - 1
                  : (activeIndex + (event.key === 'ArrowRight' ? 1 : -1) + buttons.length) % buttons.length
        buttons[nextIndex].focus()
    }

    return {
        toolbarRef,
        linkInputRef,
        toolbarStyle: {
            '--markdown-notebook-format-toolbar-top': `${top}px`,
            '--markdown-notebook-format-toolbar-left': `${left}px`,
            '--markdown-notebook-format-toolbar-shift-x': `${boundsShift.x}px`,
            '--markdown-notebook-format-toolbar-shift-y': `${boundsShift.y}px`,
        } as CSSProperties,
        isLinkEditorOpen,
        shouldFocusLinkInput,
        linkHref,
        setLinkHref,
        normalizedLinkHref,
        hasExistingLink: !!currentLinkHref,
        openableLinkHref: sanitizeNotebookLinkHref(currentLinkHref ?? ''),
        isStyleButtonActive,
        onStyleButtonClick: (style) =>
            setBlockStyle(style === 'blockquote' || !isStyleButtonActive(style) ? style : 'paragraph'),
        openLinkEditor: () => {
            setLinkHref(currentLinkHref ?? '')
            setIsLinkEditorOpen(true)
            setShouldFocusLinkInput(true)
            linkInputRef.current?.focus()
        },
        openCurrentLink: () => {
            const href = sanitizeNotebookLinkHref(currentLinkHref ?? '')
            if (href) {
                window.open(href, '_blank', 'noopener')
            }
        },
        setLink,
        removeLink: () => {
            applyInlineLink(null)
            setIsLinkEditorOpen(false)
        },
        submitLinkOnEnter: (event) => {
            // Cancel the keystroke fully: applying the link unmounts the toolbar
            // and returns focus/selection to the editor, where an uncancelled
            // Enter would still insert a paragraph and wipe the selected text
            event.preventDefault()
            event.stopPropagation()
            setLink()
        },
        // Escape hands focus back to the editor (or just closes the link editor from inside it).
        // The Lemon toolbar also adds arrow-key navigation between its buttons; quill's Toolbar
        // brings its own.
        onKeyDown: (event) => {
            if (isInLinkEditor(event.target)) {
                if (event.key === 'Escape') {
                    event.preventDefault()
                    event.stopPropagation()
                    setIsLinkEditorOpen(false)
                }
                return
            }

            if (event.key === 'Escape') {
                event.preventDefault()
                event.stopPropagation()
                returnFocusToEditor?.()
                return
            }

            if (rovingFocus) {
                moveRovingFocus(event)
            }
        },
        onMouseDown: (event) => {
            lockPosition()
            if (isInLinkEditor(event.target)) {
                return
            }
            event.preventDefault()
        },
    }
}

export function FormattingToolbar(props: FormattingToolbarProps): JSX.Element {
    const quillSurface = useQuillSurface()
    const state = useFormattingToolbarState(props, { rovingFocus: !quillSurface })

    if (quillSurface) {
        return <QuillFormattingToolbar {...props} state={state} styleButtons={TEXT_BLOCK_STYLE_BUTTONS} />
    }

    const {
        placement,
        showInlineActions,
        applyInlineMark,
        copySelection,
        askAIAboutSelection,
        btwAboutSelection,
        askAIDisabledReason,
        startInlineCommentAtSelection,
        lockPosition,
    } = props
    const { hasExistingLink, isLinkEditorOpen } = state

    return (
        <div
            className={clsx(
                'MarkdownNotebook__format-toolbar',
                'MarkdownNotebook__format-toolbar--lemon',
                `MarkdownNotebook__format-toolbar--${placement}`
            )}
            contentEditable={false}
            ref={state.toolbarRef}
            style={state.toolbarStyle}
            role="toolbar"
            aria-label="Text formatting"
            aria-orientation="horizontal"
            aria-keyshortcuts="Alt+F10"
            onKeyDown={state.onKeyDown}
            onFocusCapture={lockPosition}
            onPointerDownCapture={lockPosition}
            onTouchStartCapture={lockPosition}
            onMouseDown={state.onMouseDown}
        >
            <div
                className={clsx(
                    'MarkdownNotebook__format-style-buttons',
                    showInlineActions && 'MarkdownNotebook__format-style-buttons--separated'
                )}
                role="group"
                aria-label="Text style"
            >
                {TEXT_BLOCK_STYLE_BUTTONS.map((button) => {
                    const isActive = state.isStyleButtonActive(button.style)
                    return (
                        <LemonButton
                            key={button.label}
                            size="xsmall"
                            icon={button.icon}
                            tooltip={button.label}
                            aria-label={button.label}
                            aria-pressed={isActive}
                            active={isActive}
                            className="MarkdownNotebook__format-style-button"
                            onClick={() => state.onStyleButtonClick(button.style)}
                        >
                            {button.content}
                        </LemonButton>
                    )
                })}
            </div>
            {showInlineActions ? (
                <>
                    <LemonButton
                        size="xsmall"
                        icon={<IconBold />}
                        tooltip="Bold"
                        aria-label="Bold"
                        onClick={() => applyInlineMark('bold')}
                    />
                    <LemonButton
                        size="xsmall"
                        icon={<IconItalic />}
                        tooltip="Italic"
                        aria-label="Italic"
                        onClick={() => applyInlineMark('italic')}
                    />
                    <LemonButton
                        size="xsmall"
                        tooltip="Underline"
                        aria-label="Underline"
                        onClick={() => applyInlineMark('underline')}
                    >
                        <span className="font-semibold underline">U</span>
                    </LemonButton>
                    <LemonButton
                        size="xsmall"
                        tooltip="Strikethrough"
                        aria-label="Strikethrough"
                        onClick={() => applyInlineMark('strike')}
                    >
                        <span className="font-semibold line-through">S</span>
                    </LemonButton>
                    <LemonButton
                        size="xsmall"
                        icon={<IconCode />}
                        tooltip="Inline code"
                        aria-label="Inline code"
                        onClick={() => applyInlineMark('code')}
                    />
                    <LemonButton
                        size="xsmall"
                        icon={<IconLink />}
                        tooltip="Link"
                        aria-label="Link"
                        aria-pressed={hasExistingLink || isLinkEditorOpen}
                        active={hasExistingLink || isLinkEditorOpen}
                        onClick={state.openLinkEditor}
                    />
                    <LemonButton
                        size="xsmall"
                        icon={<IconCopy />}
                        tooltip="Copy"
                        aria-label="Copy"
                        onClick={copySelection}
                    />
                </>
            ) : null}
            {startInlineCommentAtSelection ? (
                <LemonButton
                    size="xsmall"
                    icon={<IconComment />}
                    tooltip="Comment"
                    aria-label="Comment on selection"
                    onClick={startInlineCommentAtSelection}
                />
            ) : null}
            {showInlineActions && askAIAboutSelection ? (
                <LemonButton
                    size="xsmall"
                    icon={<IconSparkles />}
                    tooltip="Ask AI"
                    aria-label="Ask AI"
                    disabledReason={askAIDisabledReason}
                    onClick={askAIAboutSelection}
                />
            ) : null}
            {btwAboutSelection ? (
                <LemonButton
                    size="xsmall"
                    icon={<IconSparkles />}
                    tooltip="Ask a side question"
                    aria-label="BTW"
                    data-attr="notebook-btw-selection"
                    disabledReason={askAIDisabledReason}
                    onClick={btwAboutSelection}
                >
                    BTW
                </LemonButton>
            ) : null}
            {showInlineActions && isLinkEditorOpen ? (
                <div className="MarkdownNotebook__format-link-editor" data-format-link-editor>
                    <LemonInput
                        size="small"
                        type="url"
                        placeholder="https://..."
                        aria-label="Link URL"
                        value={state.linkHref}
                        onChange={state.setLinkHref}
                        onPressEnter={state.submitLinkOnEnter}
                        inputRef={state.linkInputRef}
                        autoFocus={state.shouldFocusLinkInput}
                        className="MarkdownNotebook__format-link-input"
                    />
                    {hasExistingLink && state.openableLinkHref ? (
                        <LemonButton
                            size="xsmall"
                            icon={<IconExternal />}
                            tooltip="Open link in new tab"
                            aria-label="Open link in new tab"
                            onClick={state.openCurrentLink}
                        />
                    ) : null}
                    {hasExistingLink ? (
                        <LemonButton size="xsmall" status="danger" onClick={state.removeLink}>
                            Remove
                        </LemonButton>
                    ) : null}
                    <LemonButton
                        size="xsmall"
                        type="primary"
                        onClick={state.setLink}
                        disabledReason={!state.normalizedLinkHref ? 'Enter an http or https URL' : undefined}
                    >
                        {hasExistingLink ? 'Update' : 'Set'}
                    </LemonButton>
                </div>
            ) : null}
        </div>
    )
}

export function getTextBlockStyle(node: NotebookTextBlockNode): TextBlockStyle {
    if (node.type === 'heading') {
        const level = node.level ?? 1
        return level === 1 || level === 2 || level === 3 ? level : 3
    }

    return node.type === 'blockquote' ? 'blockquote' : 'paragraph'
}

export function getSelectedBlockStyle(
    textRanges: FloatingToolbarTextRange[],
    codeRanges: FloatingToolbarCodeRange[],
    listItemRanges: FloatingToolbarListItemRange[] = []
): TextBlockStyle | null {
    // Plain list items map to `null` so a mixed selection never reports a shared style.
    const styles = new Set<TextBlockStyle | null>([
        ...textRanges.map(({ node }): TextBlockStyle | null => getTextBlockStyle(node)),
        ...codeRanges.map((): TextBlockStyle | null => 'code'),
        ...listItemRanges.map(({ node }): TextBlockStyle | null => (node.blockquote ? 'blockquote' : null)),
    ])

    if (styles.size !== 1) {
        return null
    }

    return [...styles][0]
}

/** True when the selection is non-empty and every selected block sits inside a blockquote. */
export function getSelectedBlocksQuoted(
    textRanges: FloatingToolbarTextRange[],
    codeRanges: FloatingToolbarCodeRange[],
    listItemRanges: FloatingToolbarListItemRange[] = []
): boolean {
    if (codeRanges.length || (!textRanges.length && !listItemRanges.length)) {
        return false
    }

    return (
        textRanges.every(({ node }) => node.type === 'blockquote' || !!node.blockquote) &&
        listItemRanges.every(({ node }) => !!node.blockquote)
    )
}

export function getSelectedTextBlockStyle(textRanges: FloatingToolbarTextRange[]): TextBlockStyle | null {
    const firstTextRange = textRanges[0]
    if (!firstTextRange) {
        return null
    }

    const firstStyle = getTextBlockStyle(firstTextRange.node)
    return textRanges.every(({ node }) => getTextBlockStyle(node) === firstStyle) ? firstStyle : null
}

/** The href shown in the link editor — only when exactly one inline range is selected. */
export function getFloatingToolbarLinkHref(toolbar: FloatingToolbarState): string | null {
    if (toolbar.codeRanges.length) {
        return null
    }

    if (toolbar.textRanges.length === 1 && toolbar.listItemRanges.length === 0) {
        return getSelectedLinkHref(toolbar.textRanges[0].node.children, toolbar.textRanges[0].range)
    }

    if (toolbar.listItemRanges.length === 1 && toolbar.textRanges.length === 0) {
        const { node, itemIndex, range } = toolbar.listItemRanges[0]
        return getSelectedLinkHref(node.items[itemIndex]?.children ?? [], range)
    }

    return null
}
