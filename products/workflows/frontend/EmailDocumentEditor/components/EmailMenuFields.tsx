import type { Editor } from '@tiptap/core'

import { EmailBlockStyle, EmailPageStyle, fontOptions, fontUrlFor } from '@posthog/email-document/emailDocument'
import {
    DEFAULT_MENU_PADDING_X,
    DEFAULT_MENU_PADDING_Y,
    EmailMenuItem,
    MENU_SEPARATOR_MAX_LENGTH,
    safeMenuAttrs,
} from '@posthog/email-document/emailMenu'
import { safeEmailLink } from '@posthog/email-document/renderEmailHtml'
import { IconChevronDown, IconPlus, IconTrash } from '@posthog/icons'
import { LemonButton, LemonDivider, LemonInput, LemonSegmentedButton, LemonSelect } from '@posthog/lemon-ui'

import { setBlockAttribute } from '../emailCommands'
import { EmailColorField } from './fields/EmailColorField'
import { EmailFieldRow } from './fields/EmailFieldRow'
import { EmailNumberField } from './fields/EmailNumberField'
import { EmailNumberInput } from './fields/EmailNumberInput'
import { EmailSectionTitle } from './fields/EmailSectionTitle'
import { EmailWeightField } from './fields/EmailWeightField'
import { NUMBER_LIMITS } from './fields/numberLimits'

export function EmailMenuFields({
    editor,
    pos,
    attrs,
    style,
    set,
    page,
}: {
    editor: Editor
    pos: number
    attrs: Record<string, any>
    style: EmailBlockStyle
    set: (patch: Partial<EmailBlockStyle>) => void
    page: EmailPageStyle
}): JSX.Element {
    const { items, layout, separator } = safeMenuAttrs(attrs)
    const setItems = (next: EmailMenuItem[]): void => setBlockAttribute(editor, pos, 'items', next)
    const update = (index: number, patch: Partial<EmailMenuItem>): void =>
        setItems(items.map((item, i) => (i === index ? { ...item, ...patch } : item)))
    const move = (index: number, by: number): void => {
        const next = [...items]
        const [item] = next.splice(index, 1)
        next.splice(index + by, 0, item)
        setItems(next)
    }

    return (
        <>
            <div className="flex flex-col gap-2" data-attr="email-editor-menu-items">
                {items.map((item, index) => {
                    const broken = !!item.url.trim() && !safeEmailLink(item.url)
                    return (
                        <div key={index} className="flex flex-col gap-1">
                            <div className="flex items-center gap-1">
                                <LemonInput
                                    size="small"
                                    fullWidth
                                    value={item.text}
                                    placeholder="Link text"
                                    aria-label={`Link ${index + 1} text`}
                                    onChange={(text) => update(index, { text })}
                                    data-attr="email-editor-menu-text"
                                />
                                <LemonButton
                                    size="xsmall"
                                    icon={<IconChevronDown className="rotate-180" />}
                                    tooltip="Move up"
                                    aria-label={`Move link ${index + 1} up`}
                                    disabledReason={index === 0 ? 'Already first' : undefined}
                                    onClick={() => move(index, -1)}
                                />
                                <LemonButton
                                    size="xsmall"
                                    icon={<IconChevronDown />}
                                    tooltip="Move down"
                                    aria-label={`Move link ${index + 1} down`}
                                    disabledReason={index === items.length - 1 ? 'Already last' : undefined}
                                    onClick={() => move(index, 1)}
                                />
                                <LemonButton
                                    size="xsmall"
                                    icon={<IconTrash />}
                                    tooltip="Remove link"
                                    aria-label={`Remove link ${index + 1}`}
                                    onClick={() => setItems(items.filter((_, i) => i !== index))}
                                    data-attr="email-editor-menu-remove"
                                />
                            </div>
                            <LemonInput
                                size="small"
                                fullWidth
                                value={item.url}
                                placeholder="https://example.com"
                                aria-label={`Link ${index + 1} address`}
                                status={broken ? 'danger' : 'default'}
                                onChange={(url) => update(index, { url })}
                                data-attr="email-editor-menu-link"
                            />
                            {broken ? (
                                <span className="text-xs text-danger">
                                    Enter a full link, such as https://example.com, or this item won't go anywhere.
                                </span>
                            ) : null}
                        </div>
                    )
                })}
                {items.some((item) => !item.url.trim()) ? (
                    <span className="text-xs text-secondary">Items without a link are sent as plain text.</span>
                ) : null}
                <LemonButton
                    size="small"
                    type="secondary"
                    icon={<IconPlus />}
                    fullWidth
                    center
                    onClick={() => setItems([...items, { text: 'Link', url: '' }])}
                    data-attr="email-editor-menu-add"
                >
                    Add link
                </LemonButton>
            </div>
            <LemonDivider className="my-1" />
            <EmailSectionTitle>Layout</EmailSectionTitle>
            <EmailFieldRow label="Direction" group>
                <LemonSegmentedButton
                    size="xsmall"
                    fullWidth
                    value={layout}
                    onChange={(value) => setBlockAttribute(editor, pos, 'layout', value)}
                    options={[
                        { value: 'horizontal', label: 'Side by side', 'data-attr': 'email-editor-menu-horizontal' },
                        { value: 'vertical', label: 'Stacked', 'data-attr': 'email-editor-menu-vertical' },
                    ]}
                />
            </EmailFieldRow>
            {layout === 'horizontal' ? (
                <EmailFieldRow label="Separator">
                    <LemonInput
                        size="small"
                        fullWidth
                        value={separator}
                        placeholder="None"
                        onChange={(value) =>
                            setBlockAttribute(
                                editor,
                                pos,
                                'separator',
                                Array.from(value).slice(0, MENU_SEPARATOR_MAX_LENGTH).join('')
                            )
                        }
                        data-attr="email-editor-menu-separator"
                    />
                </EmailFieldRow>
            ) : null}
            <EmailFieldRow label="Item padding">
                <EmailNumberInput
                    limit={NUMBER_LIMITS.padding}
                    data-attr="email-editor-menu-padding-x"
                    aria-label="Item padding left and right"
                    prefix={
                        <span aria-hidden className="text-xs text-secondary">
                            ↔
                        </span>
                    }
                    value={style.innerPaddingX}
                    placeholder={String(DEFAULT_MENU_PADDING_X)}
                    onChange={(next) => set({ innerPaddingX: next })}
                />
                <EmailNumberInput
                    limit={NUMBER_LIMITS.padding}
                    data-attr="email-editor-menu-padding-y"
                    aria-label="Item padding top and bottom"
                    prefix={
                        <span aria-hidden className="text-xs text-secondary">
                            ↕
                        </span>
                    }
                    value={style.innerPaddingY}
                    placeholder={String(DEFAULT_MENU_PADDING_Y)}
                    onChange={(next) => set({ innerPaddingY: next })}
                />
            </EmailFieldRow>
            <LemonDivider className="my-1" />
            <EmailSectionTitle>Text</EmailSectionTitle>
            <EmailFieldRow label="Font">
                <LemonSelect
                    size="small"
                    fullWidth
                    value={style.fontFamily ?? null}
                    options={[{ value: null, label: 'Same as page' }, ...fontOptions(style.fontFamily)]}
                    data-attr="email-editor-menu-font"
                    onChange={(fontFamily) =>
                        set({ fontFamily: fontFamily ?? undefined, fontUrl: fontUrlFor(fontFamily) })
                    }
                />
            </EmailFieldRow>
            <EmailNumberField
                label="Font size"
                limit={NUMBER_LIMITS.textSize}
                value={style.fontSize}
                placeholder={page.fontSize}
                onChange={(fontSize) => set({ fontSize })}
                attr="email-editor-menu-font-size"
            />
            <EmailWeightField
                value={style.fontWeight}
                fallback={400}
                onChange={(fontWeight) => set({ fontWeight })}
                attr="email-editor-menu-weight"
            />
            <EmailNumberField
                label="Letter spacing"
                limit={NUMBER_LIMITS.letterSpacing}
                value={style.letterSpacing}
                placeholder={0}
                onChange={(letterSpacing) => set({ letterSpacing })}
                attr="email-editor-menu-letter-spacing"
            />
            <EmailColorField
                label="Link color"
                value={style.linkColor}
                placeholder={page.linkColor}
                onChange={(linkColor) => set({ linkColor })}
                attr="email-editor-menu-link-color"
            />
            <EmailColorField
                label="Text color"
                value={style.color}
                placeholder={page.textColor}
                onChange={(color) => set({ color })}
                attr="email-editor-menu-text-color"
            />
            <span className="text-xs text-secondary">Text color is for the separator and items without a link.</span>
        </>
    )
}
