import type { Editor } from '@tiptap/core'

import { IconImage } from '@posthog/icons'
import { LemonButton, LemonDivider, LemonInput } from '@posthog/lemon-ui'

import { enclosingColumns, enclosingSection, selectedBlock, setBlockAttribute, setBlockStyle } from '../emailCommands'
import { EmailBlockStyle, EmailSides, resolvePageStyle } from '../emailDocument'
import { useEmailEditorContext } from '../emailEditorContext'
import { htmlSentAsWritten, safeEmailLink } from '../renderEmailHtml'
import { EmailBoxFields } from './EmailBoxFields'
import { EmailColumnsFields } from './EmailColumnsFields'
import { EmailHtmlCodeField } from './EmailHtmlCodeField'
import { EmailMenuFields } from './EmailMenuFields'
import { EmailSectionFields } from './EmailSectionFields'
import { EmailSocialFields } from './EmailSocialFields'
import { EmailTextFields } from './EmailTextFields'
import { EmailVideoFields } from './EmailVideoFields'
import { EmailVisibilityFields } from './EmailVisibilityFields'
import { EmailAlignField } from './fields/EmailAlignField'
import { EmailColorField } from './fields/EmailColorField'
import { EmailFieldRow } from './fields/EmailFieldRow'
import { EmailNumberField } from './fields/EmailNumberField'
import { EmailNumberInput } from './fields/EmailNumberInput'
import { EmailSidesField } from './fields/EmailSidesField'
import { EmailWeightField } from './fields/EmailWeightField'
import { NUMBER_LIMITS } from './fields/numberLimits'

const DEFAULT_TEXT_PADDING: EmailSides = { top: 8, right: 0, bottom: 8, left: 0 }
const NO_PADDING: EmailSides = { top: 0, right: 0, bottom: 0, left: 0 }
const BLOCK_LABELS: Record<string, string> = {
    paragraph: 'Text',
    heading: 'Heading',
    bulletList: 'Bullet list',
    orderedList: 'Numbered list',
    blockquote: 'Quote',
    horizontalRule: 'Divider',
    emailImage: 'Image',
    emailButton: 'Button',
    emailColumns: 'Columns',
    emailSpacer: 'Spacer',
    emailMenu: 'Menu',
    emailHtml: 'Custom HTML',
    emailVideo: 'Video',
    emailSocial: 'Social icons',
}

export function EmailBlockFields({ editor }: { editor: Editor }): JSX.Element | null {
    const { pickImage } = useEmailEditorContext()
    const block = selectedBlock(editor)
    if (!block) {
        return null
    }
    const { node, pos } = block
    const type = node.type.name
    const style = (node.attrs.emailStyle ?? {}) as EmailBlockStyle
    const set = (patch: Partial<EmailBlockStyle>): void => setBlockStyle(editor, pos, patch)
    const page = resolvePageStyle(editor.state.doc.attrs.page)
    const columns = enclosingColumns(editor)
    const section = enclosingSection(editor)
    // Columns and sections show their settings below those of the block in them.
    const ownFields = type !== 'emailColumns' && type !== 'emailSection'
    const sentAsWritten = type === 'emailHtml' && htmlSentAsWritten(editor.getJSON()) !== null

    let fields: JSX.Element | null = null
    switch (type) {
        case 'paragraph':
        case 'heading':
        case 'bulletList':
        case 'orderedList':
        case 'blockquote':
            fields = (
                <>
                    <EmailTextFields editor={editor} nodeType={type} level={node.attrs.level} style={style} set={set} />
                    <EmailBoxFields key={`box-${pos}`} style={style} set={set} defaultPadding={DEFAULT_TEXT_PADDING} />
                </>
            )
            break
        case 'emailButton':
            fields = (
                <>
                    <EmailFieldRow label="Link">
                        <LemonInput
                            size="small"
                            fullWidth
                            placeholder="https://example.com"
                            value={node.attrs.href}
                            onChange={(href) => setBlockAttribute(editor, pos, 'href', href)}
                            data-attr="email-editor-button-link"
                            status={safeEmailLink(node.attrs.href) ? 'default' : 'danger'}
                        />
                    </EmailFieldRow>
                    {!node.attrs.href ? (
                        <span className="text-xs text-danger">Add a link, or this button won't go anywhere.</span>
                    ) : !safeEmailLink(node.attrs.href) ? (
                        <span className="text-xs text-danger">
                            Enter a full link, such as https://example.com, or this button won't go anywhere.
                        </span>
                    ) : null}
                    <EmailColorField
                        label="Background"
                        value={style.backgroundColor}
                        placeholder={page.buttonBackgroundColor}
                        onChange={(backgroundColor) => set({ backgroundColor })}
                        attr="email-editor-button-background"
                    />
                    <EmailColorField
                        label="Text"
                        value={style.color}
                        placeholder={page.buttonTextColor}
                        onChange={(color) => set({ color })}
                        attr="email-editor-button-color"
                    />
                    <EmailColorField
                        label="Hover background"
                        value={style.hoverBackgroundColor}
                        placeholder={style.backgroundColor ?? page.buttonBackgroundColor}
                        onChange={(hoverBackgroundColor) => set({ hoverBackgroundColor })}
                        attr="email-editor-button-hover-background"
                    />
                    <EmailColorField
                        label="Hover text"
                        value={style.hoverColor}
                        placeholder={style.color ?? page.buttonTextColor}
                        onChange={(hoverColor) => set({ hoverColor })}
                        attr="email-editor-button-hover-color"
                    />
                    <EmailNumberField
                        label="Font size"
                        limit={NUMBER_LIMITS.baseTextSize}
                        value={style.fontSize}
                        placeholder={page.fontSize}
                        onChange={(fontSize) => set({ fontSize })}
                        attr="email-editor-button-font-size"
                    />
                    <EmailWeightField
                        value={style.fontWeight}
                        fallback={600}
                        onChange={(fontWeight) => set({ fontWeight })}
                        attr="email-editor-button-weight"
                    />
                    <EmailNumberField
                        label="Corner radius"
                        limit={NUMBER_LIMITS.cornerRadius}
                        value={style.borderRadius}
                        placeholder={page.buttonBorderRadius}
                        onChange={(borderRadius) => set({ borderRadius })}
                        attr="email-editor-button-radius"
                    />
                    <EmailNumberField
                        label="Width"
                        suffix="%"
                        limit={NUMBER_LIMITS.percent}
                        value={style.buttonWidth}
                        placeholder="Auto"
                        onChange={(buttonWidth) => set({ buttonWidth })}
                        attr="email-editor-button-width"
                    />
                    <EmailFieldRow label="Inner padding">
                        <EmailNumberInput
                            limit={NUMBER_LIMITS.padding}
                            data-attr="email-editor-button-inner-x"
                            aria-label="Inner padding left and right"
                            prefix={<span className="text-xs text-secondary">↔</span>}
                            value={style.innerPaddingX}
                            placeholder="24"
                            onChange={(next) => set({ innerPaddingX: next })}
                        />
                        <EmailNumberInput
                            limit={NUMBER_LIMITS.padding}
                            data-attr="email-editor-button-inner-y"
                            aria-label="Inner padding top and bottom"
                            prefix={<span className="text-xs text-secondary">↕</span>}
                            value={style.innerPaddingY}
                            placeholder="12"
                            onChange={(next) => set({ innerPaddingY: next })}
                        />
                    </EmailFieldRow>
                    <EmailSidesField
                        key={`border-${pos}`}
                        label="Border"
                        value={
                            style.borderSides ??
                            (style.borderWidth
                                ? {
                                      top: style.borderWidth,
                                      right: style.borderWidth,
                                      bottom: style.borderWidth,
                                      left: style.borderWidth,
                                  }
                                : undefined)
                        }
                        placeholder={NO_PADDING}
                        limit={NUMBER_LIMITS.border}
                        onChange={(sides) => {
                            const widths = sides ? [sides.top, sides.right, sides.bottom, sides.left] : [0]
                            set(
                                new Set(widths).size === 1
                                    ? { borderWidth: widths[0] || undefined, borderSides: undefined }
                                    : { borderWidth: undefined, borderSides: sides }
                            )
                        }}
                        attr="email-editor-button-border"
                    />
                    {style.borderWidth || style.borderSides ? (
                        <EmailColorField
                            label="Border color"
                            value={style.borderColor}
                            placeholder="#111111"
                            onChange={(borderColor) => set({ borderColor })}
                        />
                    ) : null}
                    <EmailAlignField value={style.textAlign} onChange={(textAlign) => set({ textAlign })} />
                    <EmailBoxFields
                        key={`box-${pos}`}
                        style={style}
                        set={set}
                        defaultPadding={{ top: 12, right: 0, bottom: 12, left: 0 }}
                        showBackground={false}
                        showBorder={false}
                    />
                </>
            )
            break
        case 'emailImage':
            fields = (
                <>
                    <LemonButton
                        size="small"
                        type="secondary"
                        fullWidth
                        center
                        icon={<IconImage />}
                        data-attr="email-editor-image-replace"
                        onClick={() =>
                            pickImage((image) => {
                                const current = editor.state.doc.nodeAt(pos)
                                if (current) {
                                    editor.view.dispatch(
                                        editor.state.tr.setNodeMarkup(pos, undefined, { ...current.attrs, ...image })
                                    )
                                }
                            })
                        }
                    >
                        {node.attrs.src ? 'Replace image' : 'Choose image'}
                    </LemonButton>
                    <EmailFieldRow label="Alt text">
                        <LemonInput
                            size="small"
                            fullWidth
                            value={node.attrs.alt}
                            placeholder="Describe the image"
                            onChange={(alt) => setBlockAttribute(editor, pos, 'alt', alt)}
                            data-attr="email-editor-image-alt"
                        />
                    </EmailFieldRow>
                    <EmailFieldRow label="Link">
                        <LemonInput
                            size="small"
                            fullWidth
                            value={node.attrs.href}
                            placeholder="https://example.com"
                            onChange={(href) => setBlockAttribute(editor, pos, 'href', href)}
                            data-attr="email-editor-image-link"
                            status={node.attrs.href && !safeEmailLink(node.attrs.href) ? 'danger' : 'default'}
                        />
                    </EmailFieldRow>
                    {node.attrs.href && !safeEmailLink(node.attrs.href) ? (
                        <span className="text-xs text-danger">
                            Enter a full link, such as https://example.com, or this image won't go anywhere.
                        </span>
                    ) : null}
                    <EmailNumberField
                        label="Width"
                        limit={NUMBER_LIMITS.imageWidth}
                        value={style.width}
                        placeholder="Auto"
                        onChange={(width) => set({ width, imageScale: undefined })}
                        attr="email-editor-image-width"
                    />
                    <EmailNumberField
                        label="Corner radius"
                        limit={NUMBER_LIMITS.cornerRadius}
                        value={style.borderRadius}
                        placeholder={0}
                        onChange={(borderRadius) => set({ borderRadius })}
                        attr="email-editor-image-radius"
                    />
                    <EmailAlignField value={style.textAlign} onChange={(textAlign) => set({ textAlign })} />
                    <EmailBoxFields
                        key={`box-${pos}`}
                        style={style}
                        set={set}
                        defaultPadding={NO_PADDING}
                        showBackground={false}
                        showBorder={false}
                    />
                </>
            )
            break
        case 'horizontalRule':
            fields = (
                <>
                    <EmailColorField
                        label="Color"
                        value={style.borderColor}
                        placeholder="#dddddd"
                        onChange={(borderColor) => set({ borderColor })}
                        attr="email-editor-divider-color"
                    />
                    <EmailNumberField
                        label="Thickness"
                        limit={NUMBER_LIMITS.dividerThickness}
                        value={style.lineWidth}
                        placeholder={1}
                        onChange={(lineWidth) => set({ lineWidth })}
                        attr="email-editor-divider-thickness"
                    />
                    <EmailNumberField
                        label="Length"
                        suffix="%"
                        limit={NUMBER_LIMITS.percent}
                        value={style.width}
                        placeholder={100}
                        onChange={(width) => set({ width })}
                    />
                    <EmailBoxFields
                        key={`box-${pos}`}
                        style={style}
                        set={set}
                        defaultPadding={DEFAULT_TEXT_PADDING}
                        showBackground={false}
                        showBorder={false}
                    />
                </>
            )
            break
        case 'emailSpacer':
            fields = (
                <EmailNumberField
                    label="Height"
                    limit={NUMBER_LIMITS.spacerHeight}
                    value={node.attrs.height}
                    onChange={(height) => setBlockAttribute(editor, pos, 'height', height ?? 24)}
                    attr="email-editor-spacer-height"
                />
            )
            break
        case 'emailSocial':
            fields = (
                <>
                    <EmailSocialFields editor={editor} pos={pos} attrs={node.attrs} />
                    <EmailAlignField value={style.textAlign ?? 'center'} onChange={(textAlign) => set({ textAlign })} />
                    <EmailBoxFields
                        key={`box-${pos}`}
                        style={style}
                        set={set}
                        defaultPadding={DEFAULT_TEXT_PADDING}
                        showBorder={false}
                    />
                </>
            )
            break
        case 'emailMenu':
            fields = (
                <>
                    <EmailMenuFields editor={editor} pos={pos} attrs={node.attrs} style={style} set={set} page={page} />
                    <EmailAlignField value={style.textAlign ?? 'center'} onChange={(textAlign) => set({ textAlign })} />
                    <EmailBoxFields
                        key={`box-${pos}`}
                        style={style}
                        set={set}
                        defaultPadding={DEFAULT_TEXT_PADDING}
                        showBackground={false}
                        showBorder={false}
                    />
                </>
            )
            break
        case 'emailVideo':
            fields = (
                <>
                    <EmailVideoFields editor={editor} pos={pos} attrs={node.attrs} style={style} set={set} />
                    <EmailAlignField value={style.textAlign ?? 'center'} onChange={(textAlign) => set({ textAlign })} />
                    <EmailBoxFields
                        key={`box-${pos}`}
                        style={style}
                        set={set}
                        defaultPadding={DEFAULT_TEXT_PADDING}
                        showBorder={false}
                    />
                </>
            )
            break
        case 'emailHtml':
            fields = (
                <>
                    <EmailHtmlCodeField
                        key={pos}
                        html={String(node.attrs.html ?? '')}
                        onChange={(html) => setBlockAttribute(editor, pos, 'html', html)}
                    />
                    {sentAsWritten ? null : (
                        <EmailBoxFields
                            key={`box-${pos}`}
                            style={style}
                            set={set}
                            defaultPadding={NO_PADDING}
                            showBorder={false}
                        />
                    )}
                </>
            )
            break
        default:
            break
    }

    return (
        // Keyed by block, so one block's unfinished number never shows in another's field.
        <div key={`${type}-${pos}`} className="flex flex-col gap-1">
            {ownFields ? (
                <>
                    <h3 className="text-sm font-semibold m-0">{BLOCK_LABELS[type] ?? type}</h3>
                    {fields}
                </>
            ) : null}
            {ownFields && !(sentAsWritten && !node.attrs.emailVisibility) ? (
                <EmailVisibilityFields editor={editor} pos={pos} />
            ) : null}
            {columns ? (
                <>
                    {ownFields ? <LemonDivider className="my-1" /> : null}
                    <EmailColumnsFields
                        key={columns.columnIndex}
                        editor={editor}
                        pos={columns.pos}
                        columnIndex={columns.columnIndex}
                    />
                    <EmailVisibilityFields editor={editor} pos={columns.pos} />
                </>
            ) : null}
            {section ? (
                <>
                    {type !== 'emailSection' ? <LemonDivider className="my-1" /> : null}
                    <EmailSectionFields editor={editor} pos={section.pos} />
                    <EmailVisibilityFields editor={editor} pos={section.pos} />
                </>
            ) : null}
        </div>
    )
}
