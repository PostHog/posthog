import { NodeSelection } from '@tiptap/pm/state'
import { NodeViewProps, NodeViewWrapper } from '@tiptap/react'
import clsx from 'clsx'
import { Fragment } from 'react'

import { EmailBlockStyle, resolvePageStyle } from '../emailDocument'
import { DEFAULT_MENU_PADDING_X, DEFAULT_MENU_PADDING_Y, safeMenuAttrs } from '../emailMenu'
import { lineHeightCss, safeEmailLink } from '../renderEmailHtml'

export function EmailMenuBlockView({ node, selected, editor }: NodeViewProps): JSX.Element {
    const style = (node.attrs.emailStyle ?? {}) as EmailBlockStyle
    const page = resolvePageStyle(editor.state.doc.attrs.page)
    const { items, layout, separator } = safeMenuAttrs(node.attrs)
    const padding = style.padding ?? { top: 8, right: 0, bottom: 8, left: 0 }
    const blockSelected = selected && editor.state.selection instanceof NodeSelection
    const itemStyle: React.CSSProperties = {
        display: layout === 'vertical' ? 'block' : 'inline-block',
        padding: `${style.innerPaddingY ?? DEFAULT_MENU_PADDING_Y}px ${style.innerPaddingX ?? DEFAULT_MENU_PADDING_X}px`,
        fontFamily: style.fontFamily ?? page.fontFamily,
        fontSize: style.fontSize ?? page.fontSize,
        fontWeight: style.fontWeight,
        lineHeight: style.lineHeight ? lineHeightCss(style.lineHeight) : 'normal',
        letterSpacing: style.letterSpacing ? `${style.letterSpacing}px` : undefined,
        textTransform: style.uppercase ? 'uppercase' : undefined,
    }
    const textColor = style.color ?? page.textColor

    return (
        <NodeViewWrapper
            className={clsx('email-canvas-menu', blockSelected && 'email-canvas-selected')}
            data-drag-handle
            data-attr="email-editor-menu"
            style={{
                textAlign: style.textAlign ?? 'center',
                padding: `${padding.top}px ${padding.right}px ${padding.bottom}px ${padding.left}px`,
                backgroundColor: style.backgroundColor,
            }}
        >
            <div contentEditable={false} className="email-canvas-menu-items">
                {items.length ? (
                    items.map((item, index) => (
                        <Fragment key={index}>
                            {index > 0 && separator ? (
                                <span style={{ ...itemStyle, color: textColor }}>{separator}</span>
                            ) : null}
                            <span
                                style={{
                                    ...itemStyle,
                                    color: safeEmailLink(item.url) ? (style.linkColor ?? page.linkColor) : textColor,
                                }}
                            >
                                {item.text || ' '}
                            </span>
                        </Fragment>
                    ))
                ) : (
                    <span className="email-canvas-menu-empty">Add a link in the block's settings</span>
                )}
            </div>
        </NodeViewWrapper>
    )
}
