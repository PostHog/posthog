import type { Editor } from '@tiptap/core'

import {
    EMAIL_SOCIAL_NETWORKS,
    EMAIL_SOCIAL_STYLES,
    EmailSocialIcon,
    safeSocialAttrs,
    socialIconHref,
    socialIconUrl,
    socialNetwork,
} from '@posthog/email-document/emailSocialIcons'
import { safeEmailLink } from '@posthog/email-document/renderEmailHtml'
import { IconChevronDown, IconPlus, IconTrash } from '@posthog/icons'
import { LemonButton, LemonInput, LemonMenu, LemonSelect } from '@posthog/lemon-ui'

import { setBlockAttribute } from '../emailCommands'
import { EmailFieldRow } from './fields/EmailFieldRow'
import { EmailNumberField } from './fields/EmailNumberField'
import { NUMBER_LIMITS } from './fields/numberLimits'

export function EmailSocialFields({
    editor,
    pos,
    attrs,
}: {
    editor: Editor
    pos: number
    attrs: Record<string, any>
}): JSX.Element {
    const { icons, iconStyle, iconSize, spacing } = safeSocialAttrs(attrs)
    const setIcons = (next: EmailSocialIcon[]): void => setBlockAttribute(editor, pos, 'icons', next)
    const move = (index: number, by: number): void => {
        const next = [...icons]
        const [icon] = next.splice(index, 1)
        next.splice(index + by, 0, icon)
        setIcons(next)
    }

    return (
        <>
            <div className="flex flex-col gap-1" data-attr="email-editor-social-icons">
                {icons.map((icon, index) => {
                    const network = socialNetwork(icon.network)
                    const broken = !!icon.url.trim() && !safeEmailLink(socialIconHref(icon))
                    return (
                        <div key={`${icon.network}-${index}`} className="flex flex-col gap-0.5">
                            <div className="flex items-center gap-1">
                                <img
                                    src={socialIconUrl(icon.network, iconStyle)}
                                    alt=""
                                    width={20}
                                    height={20}
                                    className="shrink-0"
                                />
                                <LemonInput
                                    size="small"
                                    fullWidth
                                    value={icon.url}
                                    placeholder={network?.placeholder}
                                    aria-label={`${network?.label ?? icon.network} link`}
                                    status={broken ? 'danger' : 'default'}
                                    onChange={(url) =>
                                        setIcons(icons.map((other, i) => (i === index ? { ...other, url } : other)))
                                    }
                                    data-attr="email-editor-social-link"
                                />
                                <LemonButton
                                    size="xsmall"
                                    icon={<IconChevronDown className="rotate-180" />}
                                    tooltip="Move up"
                                    disabledReason={index === 0 ? 'Already first' : undefined}
                                    onClick={() => move(index, -1)}
                                />
                                <LemonButton
                                    size="xsmall"
                                    icon={<IconChevronDown />}
                                    tooltip="Move down"
                                    disabledReason={index === icons.length - 1 ? 'Already last' : undefined}
                                    onClick={() => move(index, 1)}
                                />
                                <LemonButton
                                    size="xsmall"
                                    icon={<IconTrash />}
                                    tooltip={`Remove ${network?.label ?? icon.network}`}
                                    onClick={() => setIcons(icons.filter((_, i) => i !== index))}
                                    data-attr="email-editor-social-remove"
                                />
                            </div>
                            {broken ? (
                                <span className="text-xs text-danger">
                                    Enter a full link, such as https://example.com, or this icon won't go anywhere.
                                </span>
                            ) : null}
                        </div>
                    )
                })}
                {icons.some((icon) => !icon.url.trim()) ? (
                    <span className="text-xs text-secondary">Icons without a link are sent, but go nowhere.</span>
                ) : null}
                <LemonMenu
                    items={EMAIL_SOCIAL_NETWORKS.map((network) => ({
                        label: network.label,
                        icon: <img src={socialIconUrl(network.key, iconStyle)} alt="" width={16} height={16} />,
                        onClick: () => setIcons([...icons, { network: network.key, url: '' }]),
                    }))}
                >
                    <LemonButton
                        size="small"
                        type="secondary"
                        icon={<IconPlus />}
                        fullWidth
                        center
                        data-attr="email-editor-social-add"
                    >
                        Add network
                    </LemonButton>
                </LemonMenu>
            </div>
            <EmailFieldRow label="Style">
                <LemonSelect
                    size="small"
                    fullWidth
                    value={iconStyle}
                    options={EMAIL_SOCIAL_STYLES.map((style) => ({ value: style.key, label: style.label }))}
                    onChange={(value) => setBlockAttribute(editor, pos, 'iconStyle', value)}
                    data-attr="email-editor-social-style"
                />
            </EmailFieldRow>
            <EmailNumberField
                label="Icon size"
                limit={NUMBER_LIMITS.socialIconSize}
                value={iconSize}
                onChange={(value) => setBlockAttribute(editor, pos, 'iconSize', value ?? iconSize)}
                attr="email-editor-social-size"
            />
            <EmailNumberField
                label="Spacing"
                limit={NUMBER_LIMITS.socialSpacing}
                value={spacing}
                onChange={(value) => setBlockAttribute(editor, pos, 'spacing', value ?? spacing)}
                attr="email-editor-social-spacing"
            />
        </>
    )
}
