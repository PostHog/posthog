import { useEffect, useRef } from 'react'

import type { ExploreVisualKind } from './exploreCatalog'

interface Particle {
    x: number
    y: number
    z: number
    size: number
    channel: number
    alpha: number
    u: number
}

interface CanvasPalette {
    fg: string
    primary: string
    info: string
    success: string
    destructive: string
}

const PARTICLE_COUNT = 960
const CHANNEL_COUNT = 4
const CHANNEL_Y = [-0.57, -0.19, 0.19, 0.57]

function seeded(i: number, salt: number): number {
    const v = Math.sin(i * 127.1 + salt * 311.7) * 43758.5453
    return v - Math.floor(v)
}

function hash2D(ix: number, iy: number): number {
    const v = Math.sin(ix * 127.1 + iy * 311.7) * 43758.5453123
    return v - Math.floor(v)
}

// Smooth 2D value noise in [-1, 1] for organic Perlin-like velocity and lateral flow variation.
function noise2D(x: number, y: number): number {
    const ix = Math.floor(x)
    const iy = Math.floor(y)
    const fx = x - ix
    const fy = y - iy
    const ux = fx * fx * (3 - 2 * fx)
    const uy = fy * fy * (3 - 2 * fy)
    const a = hash2D(ix, iy)
    const b = hash2D(ix + 1, iy)
    const c = hash2D(ix, iy + 1)
    const d = hash2D(ix + 1, iy + 1)
    return (a + (b - a) * ux + (c - a) * uy + (a - b - c + d) * ux * uy) * 2 - 1
}

function smoothstep(v: number): number {
    const clamped = Math.max(0, Math.min(1, v))
    return clamped * clamped * (3 - 2 * clamped)
}

function drawDot(ctx: CanvasRenderingContext2D, x: number, y: number, diameter: number): void {
    ctx.beginPath()
    ctx.arc(x, y, diameter * 0.5, 0, Math.PI * 2)
    ctx.fill()
}

function ingestPositionForU(i: number, u: number, t: number): Omit<Particle, 'u'> {
    const channel = i % CHANNEL_COUNT
    const x = -1.16 + u * 2.32
    const startY = (seeded(i, 3) * 2 - 1) * 0.86
    const chokeY = (seeded(i, 4) * 2 - 1) * 0.065
    const targetChannelY = CHANNEL_Y[channel]
    const laneJitter = (seeded(i, 5) - 0.5) * 0.075

    const baseY =
        u < 0.5
            ? startY * (1 - smoothstep(u / 0.5)) + chokeY * smoothstep(u / 0.5)
            : chokeY * (1 - smoothstep((u - 0.5) / 0.5)) + (targetChannelY + laneJitter) * smoothstep((u - 0.5) / 0.5)

    const chokeTightness = Math.exp(-Math.pow((u - 0.5) / 0.12, 2))
    const curlAmp = (1 - chokeTightness) * (u < 0.5 ? 0.14 : 0.065)
    const lateralCurl = noise2D(x * 1.9 - t * 0.35, baseY * 2.1 + t * 0.25 + channel * 1.7) * curlAmp
    const fadeEdges = Math.min(1, u * 6) * Math.min(1, (1 - u) * 6)
    const sorted = smoothstep((u - 0.5) / 0.35)

    return {
        x,
        y: baseY + lateralCurl,
        z: chokeTightness * 0.26,
        size: 2.2 + chokeTightness * 0.9 + sorted * 0.35,
        channel,
        alpha: (0.46 + chokeTightness * 0.42 + sorted * 0.32) * fadeEdges,
    }
}

function renderIngestVisual(
    ctx: CanvasRenderingContext2D,
    w: number,
    h: number,
    t: number,
    palette: CanvasPalette,
    particles: Particle[],
    reducedMotion: boolean
): void {
    const scaleX = w * 0.42
    const scaleY = h * 0.44
    const cx = w * 0.5
    const cy = h * 0.5
    const channelColors = [palette.primary, palette.info, palette.destructive, palette.success]

    // Subtle gravitational-lens background dot lattice.
    const spacing = 18
    const wellR = Math.min(w, h) * 0.46
    ctx.fillStyle = palette.fg
    ctx.globalAlpha = 0.06
    for (let gy = spacing; gy < h; gy += spacing) {
        for (let gx = spacing; gx < w; gx += spacing) {
            const dx = gx - cx
            const dy = gy - cy
            const dist = Math.hypot(dx, dy)
            const pull = Math.exp(-Math.pow(dist / wellR, 1.6)) * 14
            const angle = Math.atan2(dy, dx)
            const r = Math.max(10, dist - pull)
            drawDot(ctx, cx + Math.cos(angle) * r, cy + Math.sin(angle) * r, 2)
        }
    }

    for (let i = 0; i < PARTICLE_COUNT; i++) {
        const p = particles[i]
        let wrapped = false
        if (!reducedMotion) {
            const chokeBoost = Math.exp(-Math.pow((p.u - 0.5) / 0.14, 2)) * 0.065
            const flowNoise = noise2D(p.x * 1.6 + t * 0.25, p.y * 1.8 - t * 0.2)
            const velocity = Math.max(0.03, 0.075 + seeded(i, 1) * 0.035 + chokeBoost + flowNoise * 0.045)
            p.u += velocity * 0.016
            if (p.u >= 1) {
                p.u -= 1
                wrapped = true
            }
        }
        const target = ingestPositionForU(i, p.u, t)
        const lerp = reducedMotion || wrapped ? 1 : 0.14
        p.x += (target.x - p.x) * lerp
        p.y += (target.y - p.y) * lerp
        p.z += (target.z - p.z) * lerp
        p.size += (target.size - p.size) * lerp
        p.channel = target.channel
        p.alpha += (target.alpha - p.alpha) * lerp

        const perspective = 3.2 / (3.2 - p.z * 0.65)
        const sx = cx + p.x * scaleX * perspective
        const sy = cy + p.y * scaleY * perspective
        const sz = Math.max(2, Math.round(p.size * perspective))
        ctx.fillStyle = channelColors[p.channel % channelColors.length]
        ctx.globalAlpha = Math.max(0, Math.min(1, p.alpha))
        drawDot(ctx, sx, sy, sz)
    }
}

function renderQueryVisual(
    ctx: CanvasRenderingContext2D,
    w: number,
    h: number,
    t: number,
    palette: CanvasPalette
): void {
    const lensX = w * (0.5 + Math.sin(t * 0.48) * 0.3)
    const lensY = h * (0.5 + Math.cos(t * 0.36) * 0.22)
    const lensR = Math.min(w, h) * 0.34
    const spacing = 10

    for (let gy = spacing; gy < h - spacing; gy += spacing) {
        for (let gx = spacing; gx < w - spacing; gx += spacing) {
            const dx = gx - lensX
            const dy = gy - lensY
            const dist = Math.hypot(dx, dy)
            const inLens = Math.exp(-Math.pow(dist / lensR, 2.2))
            const clusterVal = noise2D(gx * 0.018, gy * 0.018 + 1.2)
            const isSignal = clusterVal > 0.22

            const bulge = dist > 0.5 ? inLens * Math.min(1, dist / (lensR * 0.45)) * 8.5 : 0
            const px = dist > 0.5 ? gx + (dx / dist) * bulge : gx
            const py = dist > 0.5 ? gy + (dy / dist) * bulge : gy
            const sz = inLens > 0.35 && isSignal ? 4.5 : inLens > 0.22 ? 3 : 2

            ctx.fillStyle =
                inLens > 0.3 && isSignal
                    ? clusterVal > 0.48
                        ? palette.primary
                        : clusterVal > 0.34
                          ? palette.info
                          : palette.success
                    : palette.fg
            ctx.globalAlpha = isSignal ? 0.16 + inLens * 0.82 : 0.1 + inLens * 0.24
            drawDot(ctx, px, py, sz)
        }
    }
}

function renderInboxRow(
    ctx: CanvasRenderingContext2D,
    b: number,
    cy: number,
    s: number,
    t: number,
    w: number,
    color: string,
    fg: string
): void {
    const clusterX = w * 0.19
    const cardX = w * 0.48
    const cardW = w * 0.44
    const cardH = 42
    const stepPx = 6
    const yTop = cy - cardH / 2

    for (let i = 0; i < 68; i++) {
        const ang = seeded(i + b * 99, 1) * Math.PI * 2 + t * 0.35
        const rad = Math.sqrt(seeded(i + b * 99, 2)) * (22 - s * 4)
        ctx.fillStyle = color
        ctx.globalAlpha = 0.24 + (1 - rad / 24) * 0.68
        drawDot(ctx, clusterX + Math.cos(ang) * rad, cy + Math.sin(ang) * rad, 2.6)
    }

    for (let k = 0; k < 16; k++) {
        const frac = k / 15
        const lit = frac <= s
        const px = clusterX + 28 + frac * (cardX - clusterX - 36)
        ctx.fillStyle = lit ? color : fg
        ctx.globalAlpha = lit ? 0.88 : 0.12
        drawDot(ctx, px, cy, lit ? 3.2 : 2)
    }

    const borderCols = Math.floor(cardW / stepPx)
    const borderRows = Math.floor(cardH / stepPx)
    for (let c = 0; c <= borderCols; c++) {
        const revealed = c / borderCols <= s
        const px = cardX + c * stepPx
        ctx.fillStyle = revealed ? color : fg
        ctx.globalAlpha = revealed ? 0.42 : 0.08
        drawDot(ctx, px, yTop, 2)
        drawDot(ctx, px, yTop + cardH, 2)
    }
    for (let r = 1; r < borderRows; r++) {
        const py = yTop + r * stepPx
        ctx.fillStyle = s > 0.08 ? color : fg
        ctx.globalAlpha = s > 0.08 ? 0.42 : 0.08
        drawDot(ctx, cardX, py, 2)
        ctx.fillStyle = s > 0.92 ? color : fg
        ctx.globalAlpha = s > 0.92 ? 0.42 : 0.08
        drawDot(ctx, cardX + borderCols * stepPx, py, 2)
    }

    if (s <= 0.06) {
        return
    }
    for (let r = 1; r < borderRows; r++) {
        ctx.fillStyle = color
        ctx.globalAlpha = s * 0.95
        drawDot(ctx, cardX + 9, yTop + r * stepPx, 3.2)
        drawDot(ctx, cardX + 14, yTop + r * stepPx, 3.2)
    }
    const line1Count = Math.floor(((cardW - 34) * (0.86 - b * 0.14) * s) / 5)
    const line2Count = Math.floor(((cardW - 34) * (0.6 - b * 0.08) * Math.max(0, (s - 0.18) / 0.82)) / 5)
    ctx.fillStyle = fg
    ctx.globalAlpha = s * 0.82
    for (let c = 0; c < line1Count; c++) {
        drawDot(ctx, cardX + 25 + c * 5, yTop + 13, 3.2)
    }
    ctx.globalAlpha = s * 0.36
    for (let c = 0; c < line2Count; c++) {
        drawDot(ctx, cardX + 25 + c * 5, yTop + 25, 2.6)
    }
}

function renderInboxVisual(
    ctx: CanvasRenderingContext2D,
    w: number,
    h: number,
    t: number,
    palette: CanvasPalette,
    reducedMotion: boolean
): void {
    const colors = [palette.primary, palette.info, palette.success]
    const rowY = [h * 0.23, h * 0.5, h * 0.77]
    const cycle = reducedMotion ? 3.5 : (t * 0.22) % 4.4
    for (let b = 0; b < 3; b++) {
        const s = smoothstep(Math.max(0, Math.min(1, cycle - b * 0.95)))
        renderInboxRow(ctx, b, rowY[b], s, t, w, colors[b], palette.fg)
    }
}

function renderDriveVisual(
    ctx: CanvasRenderingContext2D,
    w: number,
    h: number,
    t: number,
    palette: CanvasPalette,
    reducedMotion: boolean
): void {
    const p = reducedMotion ? 1 : Math.min(1, (t * 0.24) % 1.35)

    // Left: 12x9 user rollout grid lighting up wave by wave.
    const cols = 12
    const rows = 9
    const gx0 = w * 0.08
    const gy0 = h * 0.19
    const cell = Math.min(16, (w * 0.36) / cols)
    const activeCols = p * cols

    for (let r = 0; r < rows; r++) {
        for (let c = 0; c < cols; c++) {
            const lit = c + r * 0.15 < activeCols
            ctx.fillStyle = lit ? palette.primary : palette.fg
            ctx.globalAlpha = lit ? 0.88 : 0.14
            const sz = lit ? 4.4 : 2.6
            drawDot(ctx, gx0 + c * cell, gy0 + r * cell, sz)
        }
    }

    // Right: pure-particle conversion curve stepping up in green once rollout begins.
    const x0 = w * 0.52
    const xW = w * 0.4
    const baseY = h * 0.75
    const pts = 46

    for (let i = 0; i < pts; i++) {
        const frac = i / (pts - 1)
        const revealed = frac <= p
        const lift = frac > 0.35 ? smoothstep((frac - 0.35) / 0.55) * (h * 0.46) : 0
        const px = x0 + frac * xW
        const py = baseY - lift + Math.sin(frac * 10) * 3
        const isLifted = frac > 0.35 && revealed

        ctx.fillStyle = isLifted ? palette.success : palette.fg
        ctx.globalAlpha = revealed ? (frac > 0.35 ? 0.92 : 0.45) : 0.1
        const sz = frac > 0.35 ? 3.8 : 2.6
        drawDot(ctx, px, py, sz)

        if (isLifted && i % 2 === 0) {
            ctx.globalAlpha = 0.16
            for (let fillY = py + 8; fillY < baseY; fillY += 8) {
                drawDot(ctx, px, fillY, 2.2)
            }
        }
    }
}

export function ExploreChapterVisual({ kind }: { kind: ExploreVisualKind }): JSX.Element {
    const canvasRef = useRef<HTMLCanvasElement | null>(null)
    const kindRef = useRef<ExploreVisualKind>(kind)
    kindRef.current = kind

    useEffect(() => {
        const canvas = canvasRef.current
        if (!canvas) {
            return
        }
        const ctx = canvas.getContext('2d')
        if (!ctx) {
            return
        }

        const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches
        const particles: Particle[] = Array.from({ length: PARTICLE_COUNT }, (_, i) => {
            const initialU = seeded(i, 2)
            return { ...ingestPositionForU(i, initialU, 0), u: initialU }
        })
        let rafId = 0
        let t = 0

        const render = (): void => {
            const rect = canvas.getBoundingClientRect()
            const dpr = Math.min(window.devicePixelRatio || 1, 2)
            const w = Math.max(1, Math.floor(rect.width))
            const h = Math.max(1, Math.floor(rect.height))
            if (canvas.width !== Math.floor(w * dpr) || canvas.height !== Math.floor(h * dpr)) {
                canvas.width = Math.floor(w * dpr)
                canvas.height = Math.floor(h * dpr)
            }
            ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
            ctx.clearRect(0, 0, w, h)

            const styles = getComputedStyle(canvas)
            const fg = styles.getPropertyValue('--foreground').trim() || 'currentColor'
            const primary = styles.getPropertyValue('--primary').trim() || fg
            const palette: CanvasPalette = {
                fg,
                primary,
                info: styles.getPropertyValue('--info-foreground').trim() || primary,
                success: styles.getPropertyValue('--success-foreground').trim() || primary,
                destructive: styles.getPropertyValue('--destructive-foreground').trim() || primary,
            }

            switch (kindRef.current) {
                case 'ingest':
                    renderIngestVisual(ctx, w, h, t, palette, particles, reducedMotion)
                    break
                case 'query':
                    renderQueryVisual(ctx, w, h, t, palette)
                    break
                case 'inbox':
                    renderInboxVisual(ctx, w, h, t, palette, reducedMotion)
                    break
                case 'drive':
                    renderDriveVisual(ctx, w, h, t, palette, reducedMotion)
                    break
            }
            ctx.globalAlpha = 1
        }

        if (reducedMotion) {
            render()
            return
        }

        const tick = (): void => {
            t += 0.016
            render()
            rafId = window.requestAnimationFrame(tick)
        }
        rafId = window.requestAnimationFrame(tick)

        return () => {
            if (rafId) {
                window.cancelAnimationFrame(rafId)
            }
        }
    }, [])

    return <canvas ref={canvasRef} aria-hidden="true" className="block h-60 w-full" />
}
