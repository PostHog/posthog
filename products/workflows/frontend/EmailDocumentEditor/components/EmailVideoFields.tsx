import type { Editor } from '@tiptap/core'

import { IconImage } from '@posthog/icons'
import { LemonButton, LemonInput, LemonSegmentedButton } from '@posthog/lemon-ui'

import { setBlockAttribute } from '../emailCommands'
import { EmailBlockStyle } from '../emailDocument'
import { useEmailEditorContext } from '../emailEditorContext'
import { providerThumbnail, safeVideoAttrs, videoSource } from '../emailVideo'
import { safeEmailLink, safeImage } from '../renderEmailHtml'
import { EmailFieldRow } from './fields/EmailFieldRow'
import { EmailNumberField } from './fields/EmailNumberField'
import { NUMBER_LIMITS } from './fields/numberLimits'

export function EmailVideoFields({
    editor,
    pos,
    attrs,
    style,
    set,
}: {
    editor: Editor
    pos: number
    attrs: Record<string, any>
    style: EmailBlockStyle
    set: (patch: Partial<EmailBlockStyle>) => void
}): JSX.Element {
    const { pickImage } = useEmailEditorContext()
    const { url, thumbnail, playButton, alt } = safeVideoAttrs(attrs)
    const automatic = providerThumbnail(url)
    const source = videoSource(url)
    const broken = !!url.trim() && !safeEmailLink(url)
    const brokenThumbnail = !!thumbnail.trim() && !safeImage(thumbnail)

    return (
        <>
            <EmailFieldRow label="Video link">
                <LemonInput
                    size="small"
                    fullWidth
                    value={url}
                    placeholder="https://www.youtube.com/watch?v=…"
                    status={broken ? 'danger' : 'default'}
                    onChange={(next) => setBlockAttribute(editor, pos, 'url', next)}
                    data-attr="email-editor-video-link"
                />
            </EmailFieldRow>
            {broken ? (
                <span className="text-xs text-danger">
                    Enter a full link, such as https://www.youtube.com/watch?v=…, or the video won't open.
                </span>
            ) : !url.trim() ? (
                <span className="text-xs text-secondary">
                    Email apps can't play videos, so the thumbnail links to the video.
                </span>
            ) : null}
            <EmailFieldRow label="Thumbnail">
                <LemonInput
                    size="small"
                    fullWidth
                    value={thumbnail}
                    placeholder={automatic ? 'From YouTube' : 'https://example.com/thumbnail.png'}
                    status={brokenThumbnail ? 'danger' : 'default'}
                    onChange={(next) => setBlockAttribute(editor, pos, 'thumbnail', next)}
                    data-attr="email-editor-video-thumbnail"
                />
            </EmailFieldRow>
            <LemonButton
                size="small"
                type="secondary"
                fullWidth
                center
                icon={<IconImage />}
                onClick={() => pickImage((image) => setBlockAttribute(editor, pos, 'thumbnail', image.src))}
                data-attr="email-editor-video-thumbnail-choose"
            >
                {thumbnail ? 'Replace thumbnail' : 'Choose thumbnail'}
            </LemonButton>
            {brokenThumbnail ? (
                <span className="text-xs text-danger">
                    Enter a full image link, such as https://example.com/thumbnail.png, or this video won't show.
                </span>
            ) : !thumbnail && source?.provider === 'vimeo' ? (
                <span className="text-xs text-danger">
                    Vimeo doesn't share a thumbnail address, so choose one or this video won't show.
                </span>
            ) : !thumbnail && url.trim() && !automatic ? (
                <span className="text-xs text-danger">Choose a thumbnail, or this video won't show.</span>
            ) : null}
            <EmailFieldRow label="Play button" group>
                <LemonSegmentedButton
                    size="xsmall"
                    fullWidth
                    value={playButton ? 'on' : 'off'}
                    onChange={(value) => setBlockAttribute(editor, pos, 'playButton', value === 'on')}
                    options={[
                        { value: 'on', label: 'On', 'data-attr': 'email-editor-video-play-on' },
                        { value: 'off', label: 'Off', 'data-attr': 'email-editor-video-play-off' },
                    ]}
                />
            </EmailFieldRow>
            <EmailFieldRow label="Alt text">
                <LemonInput
                    size="small"
                    fullWidth
                    value={alt}
                    placeholder="Describe the video"
                    onChange={(next) => setBlockAttribute(editor, pos, 'alt', next)}
                    data-attr="email-editor-video-alt"
                />
            </EmailFieldRow>
            <EmailNumberField
                label="Width"
                limit={NUMBER_LIMITS.imageWidth}
                value={style.width}
                placeholder="Full"
                onChange={(width) => set({ width })}
                attr="email-editor-video-width"
            />
        </>
    )
}
