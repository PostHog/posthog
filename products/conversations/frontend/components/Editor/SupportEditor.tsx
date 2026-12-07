import './SupportEditor.scss'

import { JSONContent, TextSerializer } from '@tiptap/core'
import { EditorContent } from '@tiptap/react'

import { IconCode, IconDocument, IconImage, IconList, IconTerminal } from '@posthog/icons'

import { EmojiPickerPopover } from 'lib/components/EmojiPicker/EmojiPickerPopover'
import { RichContentNodeType } from 'lib/components/RichContentEditor/types'
import { IconBold, IconItalic, IconLink } from 'lib/lemon-ui/icons'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { LemonFileInput } from 'lib/lemon-ui/LemonFileInput'
import { LemonInput } from 'lib/lemon-ui/LemonInput'
import { lemonToast } from 'lib/lemon-ui/LemonToast'
import { Popover } from 'lib/lemon-ui/Popover'
import { Spinner } from 'lib/lemon-ui/Spinner'
import { cn } from 'lib/utils/css-classes'

import { IconOrderedList } from './IconOrderedList'
import { IconUnderline } from './IconUnderline'
import { type SupportEditorProps, supportEditorContentSize, useSupportEditor } from './useSupportEditor'

// Plain text serialization options for generateText() - used by Comment.tsx
// Extracts plain text with special handling for mentions and images
export const serializationOptions: { textSerializers?: Record<string, TextSerializer> } = {
    textSerializers: {
        [RichContentNodeType.Mention]: ({ node }) => `@member:${node.attrs.id}`,
        image: ({ node }) => `![${node.attrs.alt || 'image'}](${node.attrs.src})`,
        hardBreak: () => '\n',
    },
}

/**
 * Escape special markdown characters in plain text to prevent unintended formatting.
 * Characters: \ ` * _ { } [ ] ( ) # + - . ! |
 */
function escapeMarkdown(text: string): string {
    return text.replace(/([\\`*_{}[\]()#+\-.!|])/g, '\\$1')
}

/**
 * Escape characters that would break image alt text syntax (specifically ])
 */
function escapeAltText(text: string): string {
    return text.replace(/([\\\]])/g, '\\$1')
}

/**
 * Serialize tiptap JSON to markdown string.
 * Handles: bold, italic, code, images, mentions, hard breaks, bullet/ordered lists
 * Note: underline has no standard markdown syntax and is stripped
 */
export function serializeToMarkdown(content: JSONContent): string {
    return serializeNode(content).trim()
}

function serializeNode(node: JSONContent): string {
    if (!node) {
        return ''
    }

    // Handle text nodes with marks
    if (node.type === 'text') {
        let text = node.text || ''
        const marks = node.marks || []
        const hasCodeMark = marks.some((m) => m.type === 'code')

        // Don't escape text inside code marks (it's meant to be literal)
        // For other text, escape markdown special characters
        if (!hasCodeMark) {
            text = escapeMarkdown(text)
        }

        // Find link mark if present (needs special handling)
        const linkMark = marks.find((m) => m.type === 'link')

        for (const mark of marks) {
            switch (mark.type) {
                case 'bold':
                    text = `**${text}**`
                    break
                case 'italic':
                    text = `*${text}*`
                    break
                case 'code':
                    // For code, escape backticks by using more backticks
                    if (text.includes('`')) {
                        text = `\`\` ${text} \`\``
                    } else {
                        text = `\`${text}\``
                    }
                    break
                case 'link':
                    // Link is handled after other marks
                    break
                // underline has no markdown equivalent, skip
            }
        }

        // Apply link mark last (wraps the formatted text)
        if (linkMark && linkMark.attrs?.href) {
            const href = linkMark.attrs.href
            text = `[${text}](${href})`
        }

        return text
    }

    // Handle specific node types
    switch (node.type) {
        case 'doc':
            return (node.content || []).map(serializeNode).join('')

        case 'paragraph': {
            const content = (node.content || []).map(serializeNode).join('')
            return content + '\n\n'
        }

        case 'bulletList':
            return serializeListNode(node, false, '') + '\n\n'

        case 'orderedList':
            return serializeListNode(node, true, '') + '\n\n'

        case 'hardBreak':
            // Two spaces + newline is the standard markdown hard break
            return '  \n'

        case 'image': {
            const src = node.attrs?.src
            // Skip images with empty/missing URLs to avoid broken markdown
            if (!src) {
                return ''
            }
            const alt = escapeAltText(node.attrs?.alt || 'image')
            return `![${alt}](${src})`
        }

        case RichContentNodeType.Mention:
            return `@member:${node.attrs?.id}`

        case 'codeBlock': {
            const language = node.attrs?.language || ''
            const code = (node.content || []).map((n) => n.text || '').join('')
            return `\`\`\`${language}\n${code}\n\`\`\`\n\n`
        }

        default:
            // For unknown nodes, try to serialize children
            if (node.content) {
                return (node.content || []).map(serializeNode).join('')
            }
            return ''
    }
}

function serializeListNode(node: JSONContent, ordered: boolean, indent: string): string {
    const rawStart = Number(node.attrs?.start ?? 1)
    const start = ordered && Number.isFinite(rawStart) ? Math.max(Math.trunc(rawStart), 1) : 1
    const lines: string[] = []
    let position = 0
    for (const item of node.content || []) {
        if (item.type !== 'listItem') {
            continue
        }
        const marker = ordered ? `${start + position}. ` : '- '
        position += 1
        const childIndent = indent + ' '.repeat(marker.length)
        const blocks: { text: string; isNestedList: boolean }[] = []
        for (const child of item.content || []) {
            if (child.type === 'bulletList' || child.type === 'orderedList') {
                const nested = serializeListNode(child, child.type === 'orderedList', childIndent)
                if (nested) {
                    blocks.push({ text: nested, isNestedList: true })
                }
            } else {
                const serialized = serializeNode(child).trim()
                if (serialized) {
                    blocks.push({ text: serialized, isNestedList: false })
                }
            }
        }
        if (blocks.length === 0) {
            lines.push((indent + marker).trimEnd())
            continue
        }
        const [first, ...rest] = blocks
        if (first.isNestedList) {
            lines.push((indent + marker).trimEnd(), first.text)
        } else {
            lines.push(indent + marker + first.text.split('\n').join(`\n${childIndent}`))
        }
        for (const block of rest) {
            if (block.isNestedList) {
                lines.push(block.text)
            } else {
                lines.push(
                    block.text
                        .split('\n')
                        .map((line) => childIndent + line)
                        .join('\n')
                )
            }
        }
    }
    return lines.join('\n')
}

export function SupportEditor({
    minRows,
    maxRows,
    fillHeight = false,
    toolbarEnd,
    className,
    autoFocus = false,
    header,
    ...editorOptions
}: SupportEditorProps): JSX.Element {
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
    } = useSupportEditor({ ...editorOptions, autoFocus, notifyError: (message) => lemonToast.error(message) })
    const contentSize = supportEditorContentSize({ minRows, maxRows, fillHeight })

    return (
        <div
            ref={dropRef}
            className={cn(
                'SupportEditor flex flex-col border rounded divide-y mt-4 input-like transition-shadow',
                isDragging && 'ring-2 ring-primary ring-offset-1',
                className
            )}
            {...dragHandlers}
        >
            {header}
            <EditorContent
                editor={editor}
                className={cn('SupportEditor__content p-2', contentSize.className)}
                autoFocus={autoFocus}
                style={contentSize.style}
            />
            <div className="flex justify-between items-start gap-1 p-0.5">
                <div className="flex flex-wrap items-center min-w-0">
                    <LemonButton
                        size="small"
                        active={ttEditor?.isActive('bold')}
                        onClick={() => ttEditor?.chain().focus().toggleBold().run()}
                        icon={<IconBold />}
                        tooltip="Bold (Cmd+B)"
                    />
                    <LemonButton
                        size="small"
                        active={ttEditor?.isActive('italic')}
                        onClick={() => ttEditor?.chain().focus().toggleItalic().run()}
                        icon={<IconItalic />}
                        tooltip="Italic (Cmd+I)"
                    />
                    <LemonButton
                        size="small"
                        active={ttEditor?.isActive('underline')}
                        onClick={() => ttEditor?.chain().focus().toggleUnderline().run()}
                        icon={<IconUnderline />}
                        tooltip="Underline (Cmd+U)"
                    />
                    <LemonButton
                        size="small"
                        active={ttEditor?.isActive('bulletList')}
                        onClick={() => ttEditor?.chain().focus().toggleBulletList().run()}
                        icon={<IconList />}
                        tooltip="Bullet list (Cmd+Shift+8)"
                    />
                    <LemonButton
                        size="small"
                        active={ttEditor?.isActive('orderedList')}
                        onClick={() => ttEditor?.chain().focus().toggleOrderedList().run()}
                        icon={<IconOrderedList />}
                        tooltip="Numbered list (Cmd+Shift+7)"
                    />
                    <LemonButton
                        size="small"
                        active={ttEditor?.isActive('code')}
                        onClick={() => ttEditor?.chain().focus().toggleCode().run()}
                        icon={<IconCode />}
                        tooltip="Inline code (Cmd+E)"
                    />
                    <LemonButton
                        size="small"
                        active={ttEditor?.isActive('codeBlock')}
                        onClick={() => ttEditor?.chain().focus().toggleCodeBlock().run()}
                        icon={<IconTerminal />}
                        tooltip="Code block (Cmd+Alt+C)"
                    />
                    <Popover
                        visible={link.open}
                        onClickOutside={link.close}
                        overlay={
                            <div className="p-2 flex gap-2 items-center">
                                <LemonInput
                                    size="small"
                                    placeholder="https://..."
                                    value={link.url}
                                    onChange={link.setUrl}
                                    autoFocus
                                    onKeyDown={(e) => {
                                        if (e.key === 'Enter' && link.url) {
                                            e.preventDefault()
                                            link.apply()
                                        } else if (e.key === 'Escape') {
                                            link.close()
                                        }
                                    }}
                                />
                                <LemonButton
                                    size="small"
                                    type="primary"
                                    onClick={link.apply}
                                    disabledReason={!link.url ? 'Enter a URL' : undefined}
                                >
                                    Add
                                </LemonButton>
                                {ttEditor?.isActive('link') && (
                                    <LemonButton size="small" type="secondary" onClick={link.remove}>
                                        Remove
                                    </LemonButton>
                                )}
                            </div>
                        }
                    >
                        <LemonButton
                            size="small"
                            active={ttEditor?.isActive('link')}
                            onClick={link.openPopover}
                            icon={<IconLink />}
                            tooltip="Add link (Cmd+Shift+U)"
                        />
                    </Popover>
                    <div className="w-px h-4 bg-border mx-1" />
                    <LemonFileInput
                        key="file-upload"
                        accept={'image/*'}
                        multiple={false}
                        alternativeDropTargetRef={dropRef}
                        onChange={images.setFiles}
                        loading={images.uploading}
                        value={images.files}
                        showUploadedFiles={false}
                        callToAction={
                            <LemonButton
                                size="small"
                                icon={
                                    images.uploading ? (
                                        <Spinner className="text-lg" textColored={true} />
                                    ) : (
                                        <IconImage className="text-lg" />
                                    )
                                }
                                disabledReason={
                                    objectStorageAvailable
                                        ? undefined
                                        : 'Enable object storage to add images by dragging and dropping'
                                }
                                tooltip={objectStorageAvailable ? 'Click here or drag and drop to upload images' : null}
                            />
                        }
                    />
                    {editorOptions.onAttachFile && (
                        <LemonFileInput
                            key="file-attach"
                            accept=""
                            multiple={false}
                            onChange={attachments.setFiles}
                            loading={attachments.uploading}
                            value={attachments.files}
                            showUploadedFiles={false}
                            callToAction={
                                <LemonButton
                                    size="small"
                                    icon={
                                        attachments.uploading ? (
                                            <Spinner className="text-lg" textColored={true} />
                                        ) : (
                                            <IconDocument className="text-lg" />
                                        )
                                    }
                                    disabledReason={
                                        objectStorageAvailable ? undefined : 'Enable object storage to attach files'
                                    }
                                    tooltip={objectStorageAvailable ? 'Attach a file (max 20 MiB)' : null}
                                    data-attr="support-editor-attach-file"
                                />
                            }
                        />
                    )}
                    <EmojiPickerPopover
                        key="emoj-picker"
                        data-attr="lemon-rich-text-editor-emoji-popover"
                        onSelect={insertEmoji}
                    />
                </div>
                {toolbarEnd ? <div className="shrink-0">{toolbarEnd}</div> : null}
            </div>
        </div>
    )
}
