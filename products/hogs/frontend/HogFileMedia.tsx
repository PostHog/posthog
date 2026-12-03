import { useEffect, useState } from 'react'

const mediaTypes: Record<string, string> = {
    mp4: 'video/mp4',
    m4v: 'video/mp4',
    webm: 'video/webm',
    mov: 'video/quicktime',
    mp3: 'audio/mpeg',
    m4a: 'audio/mp4',
    wav: 'audio/wav',
    ogg: 'audio/ogg',
    oga: 'audio/ogg',
    opus: 'audio/ogg',
    flac: 'audio/flac',
    weba: 'audio/webm',
}

export function hogMediaType(path: string, type: string): string | undefined {
    const mime = type.toLowerCase().split(';')[0]
    return Object.values(mediaTypes).includes(mime) ? mime : mediaTypes[path.split('.').at(-1)?.toLowerCase() ?? '']
}

export function HogFileMedia({ blob, type, path }: { blob: Blob; type: string; path: string }): JSX.Element {
    const [url, setUrl] = useState('')
    const [failed, setFailed] = useState(false)
    useEffect(() => {
        const url = URL.createObjectURL(blob.type === type ? blob : blob.slice(0, blob.size, type))
        setFailed(false)
        setUrl(url)
        return () => URL.revokeObjectURL(url)
    }, [blob, type])
    const Player = type.startsWith('video/') ? 'video' : 'audio'
    return failed ? (
        <p role="status">This file could not be played. Download it to open it in another app.</p>
    ) : (
        <div className="HogsFiles__media">
            {url && <Player controls preload="metadata" aria-label={path} src={url} onError={() => setFailed(true)} />}
        </div>
    )
}
