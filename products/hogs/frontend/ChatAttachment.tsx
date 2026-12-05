import './chatResources.scss'

import { useCallback, useEffect, useState } from 'react'

import { IconDocument } from '@posthog/icons'

import api from 'lib/api'
import { LinkPrimitive } from 'lib/lemon-ui/Link'

import { hogFileContentUrl } from './hogFileData'
import type { HogFileEntry } from './hogFilesLogic'
import { hogUrl } from './hogSections'
import { useHogsResource } from './useHogsResource'

const imagePath = /\.(png|jpe?g|gif|webp|avif)$/i

export function ChatAttachment({ hog, path, file }: { hog: string; path: string; file?: HogFileEntry }): JSX.Element {
    const name = path.split('/').at(-1) || path
    const image = useHogsResource(
        useCallback(
            async (signal: AbortSignal) => {
                if (!file || !imagePath.test(path)) {
                    return null
                }
                const response = await api.getResponse(hogFileContentUrl(file, null), { signal })
                return response.ok ? await response.blob() : null
            },
            [file, path]
        )
    )
    const [url, setUrl] = useState('')
    useEffect(() => {
        if (!image.value) {
            return
        }
        const objectUrl = URL.createObjectURL(image.value)
        setUrl(objectUrl)
        return () => URL.revokeObjectURL(objectUrl)
    }, [image.value])
    return (
        <LinkPrimitive to={hogUrl(hog, 'files', path)} className="HogsChatAttachment" title={path}>
            {url ? <img src={url} alt={name} /> : <IconDocument aria-hidden />}
            <span>{name}</span>
        </LinkPrimitive>
    )
}
