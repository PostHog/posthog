import './hogResources.scss'

import { useEffect, useState } from 'react'

import { ToggleGroup, ToggleGroupItem } from '@posthog/quill'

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
        <div className="HogsImageView">
            <ToggleGroup
                variant="outline"
                size="sm"
                aria-label="Zoom"
                value={[String(zoom)]}
                onValueChange={(next: string[]) => {
                    if (next[0]) {
                        setZoom(Number(next[0]))
                    }
                }}
            >
                {[0, 50, 100, 200, 400].map((n) => (
                    <ToggleGroupItem key={n} value={String(n)}>
                        {n ? n + '%' : 'Fit'}
                    </ToggleGroupItem>
                ))}
            </ToggleGroup>
            <div className="HogsImageView__stage" data-zoom={zoom}>
                {url && <img src={url} alt={path.split('/').at(-1)} className={widths[zoom]} />}
            </div>
        </div>
    )
}
