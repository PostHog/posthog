import { useValues } from 'kea'
import { useEffect, useState } from 'react'

import { IconDocument } from '@posthog/icons'

import { hogFileContentLogic } from './hogFileContentLogic'

export function ChatAttachmentImage({ url, path, name }: { url: string; path: string; name: string }): JSX.Element {
    const { content } = useValues(hogFileContentLogic({ url, path }))
    const [objectUrl, setObjectUrl] = useState('')
    useEffect(() => {
        if (!content) {
            return
        }
        const next = URL.createObjectURL(content.blob)
        setObjectUrl(next)
        return () => URL.revokeObjectURL(next)
    }, [content])
    return objectUrl ? <img src={objectUrl} alt={name} /> : <IconDocument aria-hidden />
}
