import { NodeSelection } from '@tiptap/pm/state'
import { NodeViewProps, NodeViewWrapper } from '@tiptap/react'
import clsx from 'clsx'
import { useState } from 'react'

import { IconPlay } from '@posthog/icons'

import { EmailBlockStyle } from '../emailDocument'
import { VIDEO_PLAY_BUTTON_SIZE, playButtonUrl, safeVideoAttrs, videoThumbnail } from '../emailVideo'
import { canPreviewImage } from '../htmlBlockPreview'
import { safeEmailLink, safeImage } from '../renderEmailHtml'

export function EmailVideoBlockView({ node, selected, editor }: NodeViewProps): JSX.Element {
    const style = (node.attrs.emailStyle ?? {}) as EmailBlockStyle
    const attrs = safeVideoAttrs(node.attrs)
    // The email leaves out a thumbnail that isn't a safe image link, so the canvas does too.
    const thumbnail = safeImage(videoThumbnail(attrs))
    // A thumbnail with Liquid in it only becomes an address when the email is sent, so the canvas can't load it.
    const liquid = /\{[{%]/.test(thumbnail)
    const hidden = !!thumbnail && !liquid && !canPreviewImage(thumbnail, window.location.origin)
    const [failed, setFailed] = useState<string | null>(null)
    const onError = (): void => setFailed(thumbnail)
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
                {!thumbnail || liquid || hidden || failed === thumbnail ? (
                    <div className="email-canvas-image-empty">
                        <IconPlay className="text-2xl" />
                        <span>
                            {liquid
                                ? 'The thumbnail is filled in when the email is sent.'
                                : hidden
                                  ? "The editor can't show this thumbnail. Recipients still get it."
                                  : failed && failed === thumbnail
                                    ? "This thumbnail couldn't be loaded. Recipients may not see it either."
                                    : attrs.thumbnail.trim()
                                      ? "Enter a full image link for the thumbnail in the block's settings."
                                      : attrs.url
                                        ? "Choose a thumbnail in the block's settings. Only YouTube links get one automatically."
                                        : "Add a video link in the block's settings"}
                        </span>
                    </div>
                ) : attrs.playButton && safeEmailLink(attrs.url) ? (
                    <div
                        className="email-canvas-video-frame"
                        style={{
                            ...frameStyle,
                            display: 'flex',
                            backgroundImage: `url("${thumbnail.replace(/"/g, '%22')}")`,
                        }}
                    >
                        {/* A background image has no error event, so a hidden copy reports a thumbnail that won't load. */}
                        <img src={thumbnail} alt="" hidden onError={onError} />
                        <img
                            src={playButtonUrl()}
                            alt=""
                            width={VIDEO_PLAY_BUTTON_SIZE}
                            height={VIDEO_PLAY_BUTTON_SIZE}
                            draggable={false}
                        />
                    </div>
                ) : (
                    <img src={thumbnail} alt={attrs.alt} draggable={false} style={frameStyle} onError={onError} />
                )}
            </div>
        </NodeViewWrapper>
    )
}
