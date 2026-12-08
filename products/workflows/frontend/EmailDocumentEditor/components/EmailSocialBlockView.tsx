import { NodeSelection } from '@tiptap/pm/state'
import { NodeViewProps, NodeViewWrapper } from '@tiptap/react'
import clsx from 'clsx'

import { EmailBlockStyle } from '@posthog/email-document/emailDocument'
import { safeSocialAttrs, socialIconUrl, socialNetwork } from '@posthog/email-document/emailSocialIcons'

export function EmailSocialBlockView({ node, selected, editor }: NodeViewProps): JSX.Element {
    const style = (node.attrs.emailStyle ?? {}) as EmailBlockStyle
    const { icons, iconStyle, iconSize, spacing } = safeSocialAttrs(node.attrs)
    const padding = style.padding ?? { top: 8, right: 0, bottom: 8, left: 0 }
    const blockSelected = selected && editor.state.selection instanceof NodeSelection

    return (
        <NodeViewWrapper
            className={clsx('email-canvas-social', blockSelected && 'email-canvas-selected')}
            data-drag-handle
            data-attr="email-editor-social"
            style={{
                textAlign: style.textAlign ?? 'center',
                padding: `${padding.top}px ${padding.right}px ${padding.bottom}px ${padding.left}px`,
                backgroundColor: style.backgroundColor,
            }}
        >
            <div contentEditable={false} className="email-canvas-social-icons">
                {icons.length ? (
                    icons.map((icon, index) => (
                        <img
                            key={`${icon.network}-${index}`}
                            src={socialIconUrl(icon.network, iconStyle)}
                            alt={socialNetwork(icon.network)?.label ?? icon.network}
                            width={iconSize}
                            height={iconSize}
                            draggable={false}
                            className={clsx(!icon.url.trim() && 'email-canvas-social-unlinked')}
                            style={{ marginRight: index === icons.length - 1 ? 0 : spacing }}
                        />
                    ))
                ) : (
                    <span className="email-canvas-social-empty">Add a social network in the block's settings</span>
                )}
            </div>
        </NodeViewWrapper>
    )
}
