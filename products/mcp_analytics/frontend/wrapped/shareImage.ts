import { captureElementImage } from 'lib/utils/captureElementImage'

// A square post, the shape LinkedIn and X show in full in the feed.
const IMAGE_SIZE = 1080
const IMAGE_TYPE = 'image/png'

export function captureShareCard(element: HTMLElement): Promise<Blob> {
    return captureElementImage(element, {
        style: { transform: 'none', margin: '0' },
        type: IMAGE_TYPE,
        canvasWidth: IMAGE_SIZE,
        canvasHeight: IMAGE_SIZE,
        pixelRatio: 1,
    })
}
