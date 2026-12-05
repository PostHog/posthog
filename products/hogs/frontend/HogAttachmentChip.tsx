import './hogChat.scss'

import { IconDocument } from '@posthog/icons'
import { Chip, ChipClose } from '@posthog/quill'

import type { ChatAttachment } from './chatFiles'

export function HogAttachmentChip({
    file,
    disabled,
    onRemove,
}: {
    file: ChatAttachment
    disabled?: boolean
    onRemove: () => void
}): JSX.Element {
    return (
        <Chip className="max-w-full">
            <IconDocument />
            <span className="truncate">{file.path}</span>
            {file.binary && <span className="HogsChipNote">The Hog can read text files only</span>}
            <ChipClose type="button" disabled={disabled} aria-label={`Remove ${file.path}`} onClick={onRemove} />
        </Chip>
    )
}
