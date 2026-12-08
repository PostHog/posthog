import {
    canCopyImageToClipboard,
    captureElementAsImage,
    writePendingImageToClipboard,
} from 'lib/utils/copyImageToClipboard'
import { downloadFile } from 'lib/utils/dom'
import { slugify } from 'lib/utils/strings'

import type { MenuAction } from '../../menu/menuAction'
import { DESCRIPTION_ICON_CLASS, INTERACTIVE_ONLY_CLASS, TILE_PLACEHOLDER_CLASS } from '../../tiles/core/tileParts'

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

const TAB_TITLE_HEIGHT = 64
// Safari's canvas limits, the strictest of the major browsers; past them the image cannot be drawn or encoded.
const MAX_CANVAS_SIDE = 16384
const MAX_CANVAS_AREA = 16777216
const TAB_TITLE_FONT = '600 32px system-ui, sans-serif'

/** An image's size, read without decoding its pixels. */
function imageSize(image: Blob): Promise<{ width: number; height: number }> {
    // oxlint-disable-next-line react-doctor/no-create-object-url-without-revoke
    const url = URL.createObjectURL(image)
    const element = new Image()
    return new Promise<{ width: number; height: number }>((resolve, reject) => {
        element.onload = () => resolve({ width: element.naturalWidth, height: element.naturalHeight })
        element.onerror = () => reject(new Error('The browser could not read the image.'))
        element.src = url
    }).finally(() => URL.revokeObjectURL(url))
}

/** Stacks one image per tab into one, each under its tab's title. */
async function stackTabImages(tabs: { title: string; image: Blob }[], type: `image/${ImageFormat}`): Promise<Blob> {
    // Sizes are read first and each tab decoded only while it's drawn, so a large board never holds every tab at once.
    const sizes = await Promise.all(tabs.map(({ image }) => imageSize(image)))
    const canvas = document.createElement('canvas')
    const width = Math.max(...sizes.map((size) => size.width))
    const height = sizes.reduce((sum, size) => sum + TAB_TITLE_HEIGHT + size.height, 0)
    const scale = Math.min(
        1,
        MAX_CANVAS_SIDE / width,
        MAX_CANVAS_SIDE / height,
        Math.sqrt(MAX_CANVAS_AREA / (width * height))
    )
    canvas.width = Math.floor(width * scale)
    canvas.height = Math.floor(height * scale)
    const context = canvas.getContext('2d')
    if (!context) {
        throw new Error('The browser could not draw the image.')
    }
    context.scale(scale, scale)
    const style = getComputedStyle(document.body)
    context.fillStyle = style.backgroundColor || '#fff'
    context.fillRect(0, 0, width, height)
    context.font = TAB_TITLE_FONT
    context.textBaseline = 'middle'
    let top = 0
    for (const { title, image } of tabs) {
        context.fillStyle = style.color || '#000'
        context.fillText(title, 32, top + TAB_TITLE_HEIGHT / 2)
        top += TAB_TITLE_HEIGHT
        const bitmap = await createImageBitmap(image)
        context.drawImage(bitmap, 0, top)
        top += bitmap.height
        bitmap.close()
    }
    return new Promise((resolve, reject) =>
        canvas.toBlob(
            (blob) => (blob ? resolve(blob) : reject(new Error('The browser could not draw the image.'))),
            type
        )
    )
}

/**
 * Shows each tab in turn, captures it once its tiles load, then downloads them stacked as one image. `showTab` switches the tab on screen; the caller puts the person's tab back afterwards.
 */
export async function downloadBoardImage(
    root: HTMLElement,
    title: string,
    tabs: { id: string; title: string }[],
    showTab: (id: string) => void,
    format: ImageFormat
): Promise<void> {
    const type = `image/${format}` as const
    const images: { title: string; image: Blob }[] = []
    for (const tab of tabs) {
        showTab(tab.id)
        images.push({ title: tab.title, image: await capture(root, type) })
    }
    const blob = await stackTabImages(images, type)
    downloadFile(new File([blob], `${slugify(title) || 'dashboard'}.${format}`, { type: blob.type }))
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

/**
 * `copy` and `download`, each with a submenu of image formats followed by the `data` entries, such as `.json`. A panel
 * type can add its own file formats to either. `copy` has no image entry on a browser that can't put one on the clipboard.
 */
export function exportActions({
    downloadLabel,
    copyLabel,
    dataAttrPrefix,
    making,
    download,
    copy,
    downloadAll,
    data,
}: {
    downloadLabel: string
    copyLabel: string
    dataAttrPrefix: string
    /** An image is being made, so the image formats wait. The `data` entries stay open. */
    making: boolean
    download: (format: ImageFormat) => void
    copy: () => void
    /** Adds `Download dashboard as`, which draws every tab into one image. */
    downloadAll?: (format: ImageFormat) => void
    /** Non-image entries, such as `.json`, that join the image formats under `copy` and `download`. */
    data: { copy: MenuAction[]; download: MenuAction[] }
}): MenuAction[] {
    const waiting = making ? { disabledReason: 'Making the image', loading: true as const } : { disabledReason: null }
    const downloadEntry = (
        key: string,
        label: string,
        dataAttr: string,
        onFormat: (format: ImageFormat) => void,
        extra: MenuAction[] = []
    ): MenuAction => ({
        key,
        label,
        dataAttr,
        group: 'view',
        needsLoaded: true,
        disabledReason: null,
        submenu: [
            ...IMAGE_FORMATS.filter(({ format }) => canWriteImage(format)).map(({ format, label: formatLabel }) => ({
                key: format,
                label: formatLabel,
                section: 'Image',
                dataAttr: `${dataAttr}-${format}`,
                disabledReason: waiting.disabledReason,
                onSelect: () => onFormat(format),
            })),
            ...extra,
        ],
    })
    const copyImage: MenuAction | null = canCopyImageToClipboard()
        ? {
              key: 'png',
              label: '.png',
              section: 'Image',
              dataAttr: `${dataAttrPrefix}-copy-image`,
              ...waiting,
              onSelect: copy,
          }
        : null
    const actions: MenuAction[] = [
        {
            key: 'copy',
            label: copyLabel,
            dataAttr: `${dataAttrPrefix}-copy`,
            group: 'view',
            needsLoaded: true,
            disabledReason: null,
            submenu: [...(copyImage ? [copyImage] : []), ...data.copy],
        },
        downloadEntry('download', downloadLabel, `${dataAttrPrefix}-download-image`, download, data.download),
    ]
    if (downloadAll) {
        actions.push(
            downloadEntry(
                'download-all-tabs',
                'Download dashboard as',
                `${dataAttrPrefix}-download-all-tabs`,
                downloadAll
            )
        )
    }
    return actions
}
