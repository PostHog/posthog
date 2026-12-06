import { formatNumber } from './format'
import { computeFrame, type Frame, type FrameShape } from './frame'
import type { Timeline } from './timeline'
import type { PathCommand, PathProps, RectProps } from './types'

export interface RenderOptions {
    /** Decoded images by source. An image shape whose source is missing here is skipped. */
    images?: Record<string, CanvasImageSource>
    fontFamily?: string
}

const DEFAULT_FONT = 'sans-serif'

function tracePath(ctx: CanvasRenderingContext2D, commands: PathCommand[]): void {
    ctx.beginPath()
    for (const command of commands) {
        switch (command[0]) {
            case 'M':
                ctx.moveTo(command[1], command[2])
                break
            case 'L':
                ctx.lineTo(command[1], command[2])
                break
            case 'Q':
                ctx.quadraticCurveTo(command[1], command[2], command[3], command[4])
                break
            case 'C':
                ctx.bezierCurveTo(command[1], command[2], command[3], command[4], command[5], command[6])
                break
            case 'Z':
                ctx.closePath()
                break
        }
    }
}

/** Length of the outline with curves measured along their control points, which is close enough for dashing. */
function pathLength(commands: PathCommand[]): number {
    let length = 0
    let x = 0
    let y = 0
    let startX = 0
    let startY = 0
    for (const command of commands) {
        if (command[0] === 'Z') {
            length += Math.hypot(startX - x, startY - y)
            x = startX
            y = startY
            continue
        }
        for (let i = 1; i < command.length; i += 2) {
            const nextX = command[i] as number
            const nextY = command[i + 1] as number
            if (command[0] !== 'M') {
                length += Math.hypot(nextX - x, nextY - y)
            }
            x = nextX
            y = nextY
        }
        if (command[0] === 'M') {
            startX = x
            startY = y
        }
    }
    return length
}

function traceRect(ctx: CanvasRenderingContext2D, { x, y, width, height, radius = 0 }: RectProps): void {
    const r = Math.max(0, Math.min(radius, width / 2, height / 2))
    ctx.beginPath()
    if (r === 0) {
        ctx.rect(x, y, width, height)
        return
    }
    ctx.moveTo(x + r, y)
    ctx.arcTo(x + width, y, x + width, y + height, r)
    ctx.arcTo(x + width, y + height, x, y + height, r)
    ctx.arcTo(x, y + height, x, y, r)
    ctx.arcTo(x, y, x + width, y, r)
    ctx.closePath()
}

function paint(ctx: CanvasRenderingContext2D, props: { fill?: string; stroke?: string; strokeWidth?: number }): void {
    if (props.fill) {
        ctx.fillStyle = props.fill
        ctx.fill()
    }
    if (props.stroke) {
        ctx.strokeStyle = props.stroke
        ctx.lineWidth = props.strokeWidth ?? 1
        ctx.lineJoin = 'round'
        ctx.lineCap = 'round'
        ctx.stroke()
    }
}

function paintPath(ctx: CanvasRenderingContext2D, props: PathProps): void {
    tracePath(ctx, props.commands)
    if (props.gradient) {
        const { x0, y0, x1, y1, stops } = props.gradient
        const gradient = ctx.createLinearGradient(x0, y0, x1, y1)
        for (const stop of stops) {
            gradient.addColorStop(Math.min(1, Math.max(0, stop.offset)), stop.color)
        }
        ctx.fillStyle = gradient
        ctx.fill()
    } else if (props.fill) {
        ctx.fillStyle = props.fill
        ctx.fill()
    }
    if (props.stroke) {
        const drawn = props.drawn ?? 1
        if (drawn <= 0) {
            return
        }
        if (drawn < 1) {
            const length = pathLength(props.commands)
            ctx.setLineDash([length * drawn, length])
        }
        paint(ctx, { stroke: props.stroke, strokeWidth: props.strokeWidth })
    }
}

function drawShape(ctx: CanvasRenderingContext2D, shape: FrameShape, options: RenderOptions): void {
    const base = shape.props
    const opacity = base.opacity ?? 1
    if (opacity <= 0) {
        return
    }
    ctx.save()
    ctx.globalAlpha = Math.min(1, opacity)

    const anchored = shape.type !== 'path' && shape.type !== 'arrow'
    const pivotX = base.originX ?? (anchored ? shape.props.x : 0)
    const pivotY = base.originY ?? (anchored ? shape.props.y : 0)
    ctx.translate(base.translateX ?? 0, base.translateY ?? 0)
    if ((base.rotation ?? 0) !== 0 || (base.scale ?? 1) !== 1) {
        ctx.translate(pivotX, pivotY)
        ctx.rotate(((base.rotation ?? 0) * Math.PI) / 180)
        ctx.scale(base.scale ?? 1, base.scale ?? 1)
        ctx.translate(-pivotX, -pivotY)
    }

    switch (shape.type) {
        case 'rect':
            traceRect(ctx, shape.props)
            paint(ctx, shape.props)
            break
        case 'circle':
            ctx.beginPath()
            ctx.arc(shape.props.x, shape.props.y, Math.max(0, shape.props.radius), 0, Math.PI * 2)
            paint(ctx, shape.props)
            break
        case 'text':
        case 'number': {
            const { props } = shape
            const family = props.fontFamily ?? options.fontFamily ?? DEFAULT_FONT
            ctx.font = `${props.fontWeight ?? 400} ${props.fontSize}px ${family}`
            ctx.textAlign = props.align ?? 'left'
            ctx.textBaseline = 'alphabetic'
            ctx.fillStyle = props.fill
            ctx.fillText(
                shape.type === 'text' ? shape.props.text : formatNumber(shape.props.value, shape.props.format),
                props.x,
                props.y
            )
            break
        }
        case 'path':
            paintPath(ctx, shape.props)
            break
        case 'arrow': {
            const { x1, y1, x2, y2, head, stroke, strokeWidth } = shape.props
            const angle = Math.atan2(y2 - y1, x2 - x1)
            ctx.beginPath()
            ctx.moveTo(x1, y1)
            ctx.lineTo(x2, y2)
            paint(ctx, { stroke, strokeWidth })
            ctx.beginPath()
            ctx.moveTo(x2, y2)
            ctx.lineTo(x2 - head * Math.cos(angle - 0.45), y2 - head * Math.sin(angle - 0.45))
            ctx.lineTo(x2 - head * Math.cos(angle + 0.45), y2 - head * Math.sin(angle + 0.45))
            ctx.closePath()
            paint(ctx, { fill: stroke })
            break
        }
        case 'image': {
            const image = options.images?.[shape.props.src]
            if (image) {
                ctx.drawImage(image, shape.props.x, shape.props.y, shape.props.width, shape.props.height)
            }
            break
        }
    }
    ctx.restore()
}

/**
 * Draws a computed frame. The context's current transform maps the reel's logical size onto the canvas,
 * so the host decides the pixel size and this only ever works in logical units.
 */
export function drawFrame(
    ctx: CanvasRenderingContext2D,
    timeline: Timeline,
    frame: Frame,
    options: RenderOptions = {}
): void {
    const { width, height } = timeline
    ctx.save()
    ctx.clearRect(0, 0, width, height)
    ctx.beginPath()
    ctx.rect(0, 0, width, height)
    ctx.clip()
    // The camera zooms about the centre of the picture, then shifts the world under it.
    ctx.translate(width / 2, height / 2)
    ctx.scale(frame.camera.scale, frame.camera.scale)
    ctx.translate(frame.camera.translateX - width / 2, frame.camera.translateY - height / 2)
    for (const shape of frame.shapes) {
        drawShape(ctx, shape, options)
    }
    ctx.restore()
}

export function renderFrame(
    ctx: CanvasRenderingContext2D,
    timeline: Timeline,
    timeMs: number,
    options?: RenderOptions
): Frame {
    const frame = computeFrame(timeline, timeMs)
    drawFrame(ctx, timeline, frame, options)
    return frame
}
