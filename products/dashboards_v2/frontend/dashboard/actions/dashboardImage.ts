import {
    canCopyImageToClipboard,
    captureElementAsImage,
    writePendingImageToClipboard,
} from 'lib/utils/copyImageToClipboard'
import { downloadFile } from 'lib/utils/dom'
import { slugify } from 'lib/utils/strings'

import { TILE_PLACEHOLDER_CLASS } from '../../menu/ActionContextMenu'
import type { MenuAction } from '../../menu/menuAction'
import { INTERACTIVE_ONLY_CLASS } from '../../tiles/core/ContentTile'
import { DESCRIPTION_ICON_CLASS } from '../../tiles/core/DescriptionIcon'

export type ImageFormat = 'png' | 'webp'

export const IMAGE_FORMATS: { format: ImageFormat; label: string }[] = [
    { format: 'png', label: '.png' },
    { format: 'webp', label: '.webp' },
]

const LEFT_OUT = `.TileActions, .${INTERACTIVE_ONLY_CLASS}, .${DESCRIPTION_ICON_CLASS}, .react-resizable-handle, .TileGrid__drop-preview, .DashboardActions, [data-attr="dashboard-v2-add-tab"], [data-attr="dashboard-v2-save-as-board"], [data-attr="dashboard-v2-save-as-board-error"]`
const NOT_READY = `.${TILE_PLACEHOLDER_CLASS}, [aria-busy="true"]`
const CAPTURING_CLASS = 'dash-capturing'
const REPAINTING = 'canvas[data-hog-charts-paint="pending"]'
const READY_TIMEOUT_MS = 20000
const POLL_MS = 100

/** Safari's canvas cannot write WebP and quietly writes a PNG instead, so the menu offers only what the browser writes. */
export function canWriteImage(format: ImageFormat): boolean {
    return document.createElement('canvas').toDataURL(`image/${format}`).startsWith(`data:image/${format}`)
}

/** A busy element the capture leaves out never shows in the image, so it does not hold the capture back. */
function isLoading(root: HTMLElement): boolean {
    return Array.from(root.querySelectorAll(NOT_READY)).some((element) => {
        const leftOut = element.closest(LEFT_OUT)
        return !leftOut || !root.contains(leftOut)
    })
}

async function waitUntilReady(root: HTMLElement, signal?: AbortSignal): Promise<void> {
    const deadline = Date.now() + READY_TIMEOUT_MS
    do {
        await new Promise((resolve) => setTimeout(resolve, POLL_MS))
        signal?.throwIfAborted()
    } while (isLoading(root) && Date.now() < deadline)
    if (isLoading(root)) {
        throw new Error('The dashboard did not finish loading in time to capture it.')
    }
}

// A hidden tab gets no animation frames, so a timer ends the wait there and the capture can still time out or stop.
function twoFrames(): Promise<void> {
    return new Promise((resolve) => {
        const timer = setTimeout(resolve, POLL_MS)
        requestAnimationFrame(() =>
            requestAnimationFrame(() => {
                clearTimeout(timer)
                resolve()
            })
        )
    })
}

/** The class shows each tile's description under its title while the image is taken: see `ContentTile.css`. */
async function capture(root: HTMLElement, type?: `image/${ImageFormat}`, signal?: AbortSignal): Promise<Blob> {
    await waitUntilReady(root, signal)
    root.classList.add(CAPTURING_CLASS)
    try {
        // A chart sees its new height a frame after its tile's header grows, then marks its canvas pending until it
        // redraws, so the capture waits for both.
        const deadline = Date.now() + READY_TIMEOUT_MS
        do {
            await twoFrames()
            signal?.throwIfAborted()
        } while (root.querySelector(REPAINTING) && Date.now() < deadline)
        return await captureElementAsImage(root, LEFT_OUT, type)
    } finally {
        root.classList.remove(CAPTURING_CLASS)
    }
}

export async function downloadDashboardImage(root: HTMLElement, title: string, format: ImageFormat): Promise<void> {
    const blob = await capture(root, `image/${format}`)
    downloadFile(new File([blob], `${slugify(title) || 'dashboard'}.${format}`, { type: blob.type }))
}

/** Call it straight from the click, before any await: see `writePendingImageToClipboard`. The clipboard takes only PNG. */
export async function copyDashboardImage(root: HTMLElement): Promise<void> {
    const abort = new AbortController()
    const image = capture(root, undefined, abort.signal)
    try {
        await writePendingImageToClipboard(image)
    } catch (error) {
        // A refused write never reads the image, so stop waiting rather than draw it for nothing.
        abort.abort()
        throw error
    }
}

/** `download` with a format submenu, which a panel type can add its own file formats to, then `copy` on a browser that can put an image on the clipboard. */
export function imageActions({
    downloadLabel,
    copyLabel,
    dataAttrPrefix,
    making,
    download,
    copy,
}: {
    downloadLabel: string
    copyLabel: string
    dataAttrPrefix: string
    /** An image is being made, so both entries wait. */
    making: boolean
    download: (format: ImageFormat) => void
    copy: () => void
}): MenuAction[] {
    const waiting = making ? { disabledReason: 'Making the image', loading: true as const } : { disabledReason: null }
    const dataAttr = `${dataAttrPrefix}-download-image`
    const actions: MenuAction[] = [
        {
            key: 'download',
            label: downloadLabel,
            dataAttr,
            group: 'view',
            needsLoaded: true,
            ...waiting,
            submenu: IMAGE_FORMATS.filter(({ format }) => canWriteImage(format)).map(({ format, label }) => ({
                key: format,
                label,
                section: 'Image',
                dataAttr: `${dataAttr}-${format}`,
                disabledReason: waiting.disabledReason,
                onSelect: () => download(format),
            })),
        },
    ]
    if (canCopyImageToClipboard()) {
        actions.push({
            key: 'copy',
            label: copyLabel,
            dataAttr: `${dataAttrPrefix}-copy-image`,
            group: 'view',
            needsLoaded: true,
            ...waiting,
            onSelect: copy,
        })
    }
    return actions
}
