import './SupportEditor.scss'

import type { ChainedCommands } from '@tiptap/core'
import { EditorContent } from '@tiptap/react'
import { type ReactNode, useRef } from 'react'

import { IconCode, IconDocument, IconImage, IconList, IconTerminal } from '@posthog/icons'
import {
    Button,
    ComposerContent,
    ComposerHeader,
    ComposerInput,
    ComposerToolbar,
    ComposerToolbarEnd,
    type ComposerTone,
    Input,
    Popover,
    PopoverContent,
    PopoverTrigger,
    toast,
    ToolbarButton,
    ToolbarSeparator,
} from '@posthog/quill'

import { IconBold, IconItalic, IconLink } from 'lib/lemon-ui/icons'
import { QuillSurfaceContext } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { cn } from 'lib/utils/css-classes'

import { QuillEmojiPickerPopover } from '~/layout/navigation-3000/sidepanel/panels/discussion/quill/QuillEmojiPickerPopover'

import { IconOrderedList } from './IconOrderedList'
import { IconUnderline } from './IconUnderline'
import { type SupportEditorProps, supportEditorContentSize, useSupportEditor } from './useSupportEditor'

export type QuillSupportEditorProps = SupportEditorProps & {
    tone?: ComposerTone
    /** Extra buttons after the insert actions in the bottom row, such as a macro menu. Render `ToolbarButton`s. */
    actions?: ReactNode
}

/**
 * The support editor as a quill composer: formatting in a top row, the text, then a bottom row of
 * insert actions that ends with `toolbarEnd` (the caller's send button). Same behavior as
 * `SupportEditor`, through `useSupportEditor`.
 */
export function QuillSupportEditor({
    minRows,
    maxRows,
    fillHeight = false,
    toolbarEnd,
    actions,
    className,
    tone = 'default',
    autoFocus = false,
    header,
    disabled = false,
    ...editorOptions
}: QuillSupportEditorProps): JSX.Element {
    const {
        editor,
        ttEditor,
        dropRef,
        isDragging,
        dragHandlers,
        objectStorageAvailable,
        insertEmoji,
        link,
        images,
        attachments,
    } = useSupportEditor({
        ...editorOptions,
        disabled,
        autoFocus,
        notifyError: (message) => toast.error({ title: message }),
    })
    const contentSize = supportEditorContentSize({ minRows, maxRows, fillHeight })
    const imageInputRef = useRef<HTMLInputElement>(null)
    const fileInputRef = useRef<HTMLInputElement>(null)

    const run = (command: (chain: ChainedCommands) => boolean) => (): void => {
        if (ttEditor) {
            command(ttEditor.chain().focus())
        }
    }

    const formatButton = (
        label: string,
        mark: string,
        command: (chain: ChainedCommands) => boolean,
        icon: ReactNode
    ): JSX.Element => (
        <ToolbarButton
            size="icon"
            aria-label={label}
            tooltip={label}
            pressed={!!ttEditor?.isActive(mark)}
            onClick={run(command)}
        >
            {icon}
        </ToolbarButton>
    )

    return (
        // The emoji type-ahead and code blocks inside read this to take their quill look.
        <QuillSurfaceContext.Provider value={true}>
            <ComposerInput
                ref={dropRef}
                tone={tone}
                aria-disabled={disabled || undefined}
                className={cn(
                    'SupportEditor SupportEditor--quill',
                    isDragging && 'ring-2 ring-ring',
                    fillHeight && 'min-h-0 flex-1',
                    className
                )}
                {...dragHandlers}
                onDrop={(e) => {
                    dragHandlers.onDrop()
                    // Matches the Lemon editor's file input, which takes the first dropped file as an image.
                    const [file] = Array.from(e.dataTransfer.files)
                    if (!file) {
                        return
                    }
                    e.preventDefault()
                    if (objectStorageAvailable) {
                        images.setFiles([file])
                    }
                }}
            >
                {header ? <ComposerHeader>{header}</ComposerHeader> : null}
                <ComposerToolbar placement="top" aria-label="Formatting">
                    {formatButton('Bold (Cmd+B)', 'bold', (chain) => chain.toggleBold().run(), <IconBold />)}
                    {formatButton('Italic (Cmd+I)', 'italic', (chain) => chain.toggleItalic().run(), <IconItalic />)}
                    {formatButton(
                        'Underline (Cmd+U)',
                        'underline',
                        (chain) => chain.toggleUnderline().run(),
                        <IconUnderline />
                    )}
                    <ToolbarSeparator />
                    <Popover open={link.open} onOpenChange={(open) => (open ? link.openPopover() : link.close())}>
                        <PopoverTrigger
                            render={
                                <ToolbarButton
                                    size="icon"
                                    aria-label="Add link (Cmd+Shift+U)"
                                    tooltip="Add link (Cmd+Shift+U)"
                                    pressed={!!ttEditor?.isActive('link')}
                                />
                            }
                        >
                            <IconLink />
                        </PopoverTrigger>
                        <PopoverContent side="bottom" align="start" className="flex flex-row items-center gap-2 p-2">
                            <Input
                                size="sm"
                                aria-label="Link URL"
                                placeholder="https://..."
                                value={link.url}
                                onChange={(e) => link.setUrl(e.target.value)}
                                autoFocus
                                onKeyDown={(e) => {
                                    if (e.key === 'Enter' && link.url) {
                                        e.preventDefault()
                                        link.apply()
                                    }
                                }}
                            />
                            <Button
                                variant="primary"
                                onClick={link.apply}
                                disabledReason={!link.url ? 'Enter a URL' : undefined}
                            >
                                Add
                            </Button>
                            {ttEditor?.isActive('link') && (
                                <Button variant="outline" onClick={link.remove}>
                                    Remove
                                </Button>
                            )}
                        </PopoverContent>
                    </Popover>
                    {formatButton(
                        'Numbered list (Cmd+Shift+7)',
                        'orderedList',
                        (chain) => chain.toggleOrderedList().run(),
                        <IconOrderedList />
                    )}
                    {formatButton(
                        'Bullet list (Cmd+Shift+8)',
                        'bulletList',
                        (chain) => chain.toggleBulletList().run(),
                        <IconList />
                    )}
                    <ToolbarSeparator />
                    {formatButton('Inline code (Cmd+E)', 'code', (chain) => chain.toggleCode().run(), <IconCode />)}
                    {formatButton(
                        'Code block (Cmd+Alt+C)',
                        'codeBlock',
                        (chain) => chain.toggleCodeBlock().run(),
                        <IconTerminal />
                    )}
                </ComposerToolbar>
                <ComposerContent className={cn(fillHeight && 'flex min-h-0 flex-1 flex-col')}>
                    <EditorContent
                        editor={editor}
                        className={cn('SupportEditor__content px-2.5 py-1', contentSize.className)}
                        autoFocus={autoFocus}
                        style={contentSize.style}
                    />
                </ComposerContent>
                <input
                    ref={imageInputRef}
                    type="file"
                    accept="image/*"
                    className="hidden"
                    onChange={(event) => {
                        images.setFiles(Array.from(event.target.files ?? []).slice(0, 1))
                        event.target.value = ''
                    }}
                />
                <input
                    ref={fileInputRef}
                    type="file"
                    className="hidden"
                    onChange={(event) => {
                        attachments.setFiles(Array.from(event.target.files ?? []).slice(0, 1))
                        event.target.value = ''
                    }}
                />
                <ComposerToolbar aria-label="Message actions">
                    <ToolbarButton
                        size="icon"
                        aria-label="Add image"
                        tooltip="Add an image, or drag and drop one"
                        loading={images.uploading}
                        disabledReason={objectStorageAvailable ? undefined : 'Enable object storage to add images'}
                        onClick={() => imageInputRef.current?.click()}
                    >
                        <IconImage />
                    </ToolbarButton>
                    {editorOptions.onAttachFile && (
                        <ToolbarButton
                            size="icon"
                            aria-label="Attach a file"
                            tooltip="Attach a file (max 20 MiB)"
                            loading={attachments.uploading}
                            disabledReason={
                                objectStorageAvailable ? undefined : 'Enable object storage to attach files'
                            }
                            onClick={() => fileInputRef.current?.click()}
                            data-attr="support-editor-attach-file"
                        >
                            <IconDocument />
                        </ToolbarButton>
                    )}
                    <QuillEmojiPickerPopover
                        onSelect={insertEmoji}
                        align="start"
                        trigger={
                            <ToolbarButton
                                size="icon"
                                aria-label="Add emoji"
                                tooltip="Add emoji"
                                data-attr="lemon-rich-text-editor-emoji-popover"
                            />
                        }
                    />
                    {actions}
                    {toolbarEnd ? <ComposerToolbarEnd>{toolbarEnd}</ComposerToolbarEnd> : null}
                </ComposerToolbar>
            </ComposerInput>
        </QuillSurfaceContext.Provider>
    )
}
