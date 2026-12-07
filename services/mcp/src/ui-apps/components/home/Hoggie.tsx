import { cn } from '@posthog/quill'

export interface HoggieImage {
    src: string
    aspectRatio: number
}

export function Hoggie({ image, className }: { image: HoggieImage; className?: string }): JSX.Element {
    return (
        <img
            src={image.src}
            alt=""
            loading="lazy"
            draggable={false}
            className={cn('pointer-events-none select-none object-contain', className)}
            style={{ aspectRatio: image.aspectRatio }}
        />
    )
}
