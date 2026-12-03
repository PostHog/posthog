import { NodeSelection } from '@tiptap/pm/state'
import { NodeViewProps, NodeViewWrapper } from '@tiptap/react'
import clsx from 'clsx'

import { IconPlay } from '@posthog/icons'

import { EmailBlockStyle } from '../emailDocument'
import { VIDEO_PLAY_BUTTON_SIZE, playButtonUrl, safeVideoAttrs, videoThumbnail } from '../emailVideo'

export function EmailVideoBlockView({ node, selected, editor }: NodeViewProps): JSX.Element {
    const style = (node.attrs.emailStyle ?? {}) as EmailBlockStyle
    const attrs = safeVideoAttrs(node.attrs)
    const thumbnail = videoThumbnail(attrs)
    const padding = style.padding ?? { top: 8, right: 0, bottom: 8, left: 0 }
    const align = style.textAlign ?? 'center'
    const blockSelected = selected && editor.state.selection instanceof NodeSelection
    const frameStyle: React.CSSProperties = {
        display: 'block',
        width: '100%',
        maxWidth: style.width ? `${style.width}px` : undefined,
        marginLeft: align === 'left' ? 0 : 'auto',
        marginRight: align === 'right' ? 0 : 'auto',
    }

    return (
        <NodeViewWrapper
            className={clsx('email-canvas-video', blockSelected && 'email-canvas-selected')}
            data-drag-handle
            data-attr="email-editor-video"
            style={{
                padding: `${padding.top}px ${padding.right}px ${padding.bottom}px ${padding.left}px`,
                backgroundColor: style.backgroundColor,
            }}
        >
            <div contentEditable={false}>
                {!thumbnail ? (
                    <div className="email-canvas-image-empty">
                        <IconPlay className="text-2xl" />
                        <span>
                            {attrs.url
                                ? 'Choose a thumbnail in the block’s settings. Only YouTube links get one automatically.'
                                : 'Add a video link in the block’s settings'}
                        </span>
                    </div>
                ) : attrs.playButton ? (
                    <div
                        className="email-canvas-video-frame"
                        style={{
                            ...frameStyle,
                            display: 'flex',
                            backgroundImage: `url("${thumbnail.replace(/"/g, '%22')}")`,
                        }}
                    >
                        <img
                            src={playButtonUrl()}
                            alt=""
                            width={VIDEO_PLAY_BUTTON_SIZE}
                            height={VIDEO_PLAY_BUTTON_SIZE}
                            draggable={false}
                        />
                    </div>
                ) : (
                    <img src={thumbnail} alt={attrs.alt} draggable={false} style={frameStyle} />
                )}
            </div>
        </NodeViewWrapper>
    )
}
