import { useEffect, useState } from 'react'

import { Button } from '@posthog/quill'

const widths: Record<number, string> = {
    0: 'max-w-full max-h-[520px]',
    50: 'max-w-none w-1/2',
    100: 'max-w-none w-full',
    200: 'max-w-none w-[200%]',
    400: 'max-w-none w-[400%]',
}
export function HogFileImage({ blob, path }: { blob: Blob; path: string }): JSX.Element {
    const [url, setUrl] = useState('')
    const [zoom, setZoom] = useState(0)
    useEffect(() => {
        const url = URL.createObjectURL(blob)
        setUrl(url)
        return () => URL.revokeObjectURL(url)
    }, [blob])
    return (
        <div className="my-3">
            <div className="mb-2 flex gap-1">
                {[0, 50, 100, 200, 400].map((n) => (
                    <Button key={n} aria-pressed={zoom === n} onClick={() => setZoom(n)}>
                        {n ? n + '%' : 'Fit'}
                    </Button>
                ))}
            </div>
            <div className="overflow-auto">
                {url && <img src={url} alt={path.split('/').at(-1)} className={widths[zoom]} />}
            </div>
        </div>
    )
}
