import { JSONContent } from '@tiptap/core'
import CodeBlockLowlight from '@tiptap/extension-code-block-lowlight'
import ExtensionDocument from '@tiptap/extension-document'
import { Image } from '@tiptap/extension-image'
import { Underline } from '@tiptap/extension-underline'
import { Plugin, PluginKey, TextSelection } from '@tiptap/pm/state'
import { Extension, NodeViewContent, NodeViewProps, NodeViewWrapper, ReactNodeViewRenderer } from '@tiptap/react'
import StarterKit from '@tiptap/starter-kit'
import { common, createLowlight } from 'lowlight'

import { IconCopy } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { EmojiSuggestionExtension } from 'lib/components/RichContentEditor/EmojiSuggestionExtension'
import { LinkExtension } from 'lib/components/RichContentEditor/LinkExtension'
import { MentionsExtension } from 'lib/components/RichContentEditor/MentionsExtension'
import { RichContentNodeMention } from 'lib/components/RichContentEditor/RichContentNodeMention'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { copyToClipboard } from 'lib/utils/copyToClipboard'

const lowlight = createLowlight(common)
lowlight.register('plaintext', () => ({ contains: [] }))

function SupportCodeBlockComponent({ node }: NodeViewProps): JSX.Element {
    const quill = useQuillSurface()
    const code = node.textContent
    const copy = (): void => void copyToClipboard(code, 'code')

    return (
        <NodeViewWrapper className="SupportEditor__code-block">
            <div className="SupportEditor__code-block-copy" contentEditable={false}>
                {quill ? (
                    <Button size="icon-sm" aria-label="Copy code" tooltip="Copy code" onClick={copy}>
                        <IconCopy />
                    </Button>
                ) : (
                    <LemonButton size="xsmall" icon={<IconCopy />} onClick={copy} tooltip="Copy code" />
                )}
            </div>
            <pre>
                <code>
                    <NodeViewContent />
                </code>
            </pre>
        </NodeViewWrapper>
    )
}

const SupportCodeBlockExtension = CodeBlockLowlight.extend({
    addNodeView() {
        return ReactNodeViewRenderer(SupportCodeBlockComponent)
    },
    addKeyboardShortcuts() {
        return {
            ...this.parent?.(),
            Tab: ({ editor }) => {
                if (editor.isActive('codeBlock')) {
                    editor.commands.insertContent('\t')
                    return true
                }
                return false
            },
            'Shift-Tab': ({ editor }) => {
                if (editor.isActive('codeBlock')) {
                    return true
                }
                return false
            },
        }
    },
}).configure({ lowlight })

type LinkShortcutExtensionOptions = {
    onLinkShortcut: () => void
}

export const LinkShortcutExtension = Extension.create<LinkShortcutExtensionOptions>({
    name: 'link-shortcut',

    addOptions() {
        return {
            onLinkShortcut: () => {},
        }
    },

    addKeyboardShortcuts() {
        return {
            'Mod-Shift-u': () => {
                this.options.onLinkShortcut()
                return true
            },
        }
    },
})

type EscapeShortcutExtensionOptions = {
    onPressEscape: () => void
}

// Lowest priority so open suggestion menus (mentions, emoji, macros) claim Escape first.
export const EscapeShortcutExtension = Extension.create<EscapeShortcutExtensionOptions>({
    name: 'escape-shortcut',
    priority: 1,

    addOptions() {
        return {
            onPressEscape: () => {},
        }
    },

    addKeyboardShortcuts() {
        return {
            Escape: () => {
                this.options.onPressEscape()
                return false
            },
        }
    },
})

export type SupportEditorAttachment = {
    id: string
    url: string
    name: string
}

// Matches CONVERSATIONS_MAX_IMAGE_BYTES on the backend, which rejects anything larger.
export const MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024

export const DEFAULT_INITIAL_CONTENT: JSONContent = {
    type: 'doc',
    content: [
        {
            type: 'paragraph',
            content: [],
        },
    ],
}

const ImageExtension = Image.configure({
    HTMLAttributes: {
        class: 'SupportEditor__image',
    },
    allowBase64: false,
})

const SupportLinkExtension = LinkExtension.configure({
    openOnClick: false, // Don't open links when clicking in editor
    HTMLAttributes: {
        class: 'SupportEditor__link',
        rel: 'noopener noreferrer',
        target: '_blank',
    },
})

/** True when the whole string is a single http(s) URL with no whitespace. */
function isSingleHttpUrl(text: string): boolean {
    if (!text || /\s/.test(text)) {
        return false
    }
    try {
        const { protocol } = new URL(text)
        return protocol === 'http:' || protocol === 'https:'
    } catch {
        return false
    }
}

// TipTap's built-in linkOnPaste only wraps the selection when linkify matches the
// clipboard text exactly, which it fails to do for some long URLs, leaving the
// selection overwritten with plain text instead of hyperlinked. Handle the
// "URL pasted over a selection" case ourselves so URL length doesn't matter.
const LinkOnPasteExtension = Extension.create({
    name: 'supportLinkOnPaste',
    priority: 150, // Run before the Link extension's own paste handler
    addProseMirrorPlugins() {
        const linkType = this.editor.schema.marks.link
        return [
            new Plugin({
                key: new PluginKey('supportLinkOnPaste'),
                props: {
                    handlePaste: (view, event) => {
                        const { selection } = view.state
                        // Only wrap a non-empty text selection. Node selections (e.g. an image)
                        // can't hold inline marks, so let those pastes fall through untouched.
                        if (!(selection instanceof TextSelection) || selection.empty || !linkType) {
                            return false
                        }
                        const text = event.clipboardData?.getData('text/plain').trim()
                        if (!text || !isSingleHttpUrl(text)) {
                            return false
                        }
                        view.dispatch(
                            view.state.tr.addMark(selection.from, selection.to, linkType.create({ href: text }))
                        )
                        return true
                    },
                },
            }),
        ]
    },
})

export const SUPPORT_EXTENSIONS = [
    MentionsExtension,
    EmojiSuggestionExtension,
    RichContentNodeMention,
    ExtensionDocument,
    StarterKit.configure({
        document: false,
        link: false, // We use our own Link extension
        heading: false,
        blockquote: false,
        codeBlock: false, // We use our own SupportCodeBlockExtension
        horizontalRule: false,
        strike: false,
        underline: false, // Registered explicitly below
    }),
    Underline, // Cmd+U
    ImageExtension,
    SupportLinkExtension,
    LinkOnPasteExtension,
    SupportCodeBlockExtension,
]

export const SUPPORT_PREVIEW_EXTENSIONS = [
    MentionsExtension,
    RichContentNodeMention,
    ExtensionDocument,
    StarterKit.configure({
        document: false,
        link: false, // We use our own Link extension
        codeBlock: false, // We use our own SupportCodeBlockExtension
        underline: false, // Registered explicitly below
    }),
    Underline,
    ImageExtension,
    SupportLinkExtension,
    SupportCodeBlockExtension,
]
