import { useEffect, useRef, useState } from 'react'

import { htmlBlockPreviewDocument, uploadedImageDataUrls, uploadedImagePaths } from '../htmlBlockPreview'

const MIN_HEIGHT = 20

function escapeAttribute(value: string): string {
    return value.replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;')
}

/**
 * Shows an image the way the html block's preview does: in a frame whose policy refuses every request to PostHog, even
 * one that another host redirects there, so the request can't carry the viewer's session.
 */
export function EmailThumbnailFrame({
    src,
    alt,
    cover,
    onError,
}: {
    src: string
    alt: string
    cover: boolean
    onError: () => void
}): JSX.Element {
    const iframeRef = useRef<HTMLIFrameElement>(null)
    const probeRef = useRef<HTMLIFrameElement>(null)
    const [height, setHeight] = useState<number | null>(null)
    const fit = cover ? 'html,body{height:100%}img{height:100%;object-fit:cover}' : 'img{height:auto}'
    const html = `<style>html,body{margin:0}img{display:block;width:100%}${fit}</style><img src="${escapeAttribute(src)}" alt="${escapeAttribute(alt)}">`
    const imagePaths = uploadedImagePaths(html, window.location.origin).join(' ')
    const [uploaded, setUploaded] = useState<{ paths: string; images: Record<string, string> }>({
        paths: '',
        images: {},
    })

    useEffect(() => {
        if (!imagePaths) {
            return
        }
        let cancelled = false
        void uploadedImageDataUrls(imagePaths.split(' '), window.location.origin).then((images) => {
            if (!cancelled) {
                setUploaded({ paths: imagePaths, images })
            }
        })
        return () => {
            cancelled = true
        }
    }, [imagePaths])

    // An uploaded image is refused by the policy until its inline copy arrives, which would read as a broken image.
    const ready = !imagePaths || uploaded.paths === imagePaths
    const srcDoc = ready ? htmlBlockPreviewDocument(html, window.location.origin, uploaded.images) : ''

    // The shown frame has no origin, so the image is read from a hidden copy that shares the app's origin. The copy runs
    // no script, and the same policy covers it.
    const measure = (): void => {
        const image = probeRef.current?.contentDocument?.querySelector('img')
        if (!image) {
            return
        }
        if (!image.complete || image.naturalWidth === 0) {
            onError()
            return
        }
        setHeight(Math.max(MIN_HEIGHT, Math.ceil(image.getBoundingClientRect().height)))
    }
    const measureRef = useRef(measure)
    measureRef.current = measure

    useEffect(() => {
        const iframe = iframeRef.current
        if (cover || !iframe) {
            return
        }
        const observer = new ResizeObserver(() => measureRef.current())
        observer.observe(iframe)
        return () => observer.disconnect()
    }, [cover, ready])

    if (!ready) {
        return <div className="w-full h-full" style={{ minHeight: cover ? undefined : MIN_HEIGHT }} />
    }
    return (
        <div className="relative w-full h-full">
            <iframe
                ref={iframeRef}
                title="Video thumbnail"
                sandbox=""
                scrolling="no"
                srcDoc={srcDoc}
                className="block w-full border-0 pointer-events-none"
                style={{ height: cover ? '100%' : (height ?? MIN_HEIGHT) }}
            />
            <iframe
                ref={probeRef}
                aria-hidden
                tabIndex={-1}
                // allow-same-origin only lets the image be read. Without allow-scripts nothing in it can run.
                sandbox="allow-same-origin"
                scrolling="no"
                srcDoc={srcDoc}
                onLoad={measure}
                className="absolute top-0 left-0 w-full h-full border-0 pointer-events-none invisible"
            />
        </div>
    )
}
