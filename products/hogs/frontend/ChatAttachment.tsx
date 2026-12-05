import './chatResources.scss'

import { IconDocument } from '@posthog/icons'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import { ChatAttachmentImage } from './ChatAttachmentImage'
import { hogFileContentUrl } from './hogFileData'
import type { HogFileEntry } from './hogFilesLogic'
import { hogUrl } from './hogSections'

const imagePath = /\.(png|jpe?g|gif|webp|avif)$/i

export function ChatAttachment({ hog, path, file }: { hog: string; path: string; file?: HogFileEntry }): JSX.Element {
    const name = path.split('/').at(-1) || path
    const imageUrl = file && imagePath.test(path) ? hogFileContentUrl(file, null) : null
    return (
        <LinkPrimitive to={hogUrl(hog, 'files', path)} className="HogsChatAttachment" title={path}>
            {imageUrl ? <ChatAttachmentImage url={imageUrl} path={path} name={name} /> : <IconDocument aria-hidden />}
            <span>{name}</span>
        </LinkPrimitive>
    )
}
