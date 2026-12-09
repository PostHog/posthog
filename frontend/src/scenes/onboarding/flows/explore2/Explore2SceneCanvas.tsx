import { useEffect, useRef } from 'react'

import type { ExploreVisualKind } from '../explore/exploreCatalog'

export type Explore2SceneKind = ExploreVisualKind | 'landing'

interface Particle {
    x: number
    y: number
    size: number
    alpha: number
    colorIdx: number // -1 = fg, 0 = primary, 1 = info, 2 = destructive, 3 = success
    u: number
}

interface TargetState {
    x: number
    y: number
    size: number
    alpha: number
    colorIdx: number
    snap?: boolean
}

interface Palette {
    fg: string
    primary: string
    info: string
    destructive: string
    success: string
}

const PARTICLE_COUNT = 1000
const CHANNEL_OFFSETS = [-0.62, -0.21, 0.21, 0.62]

function seeded(i: number, salt: number): number {
    const v = Math.sin(i * 127.1 + salt * 311.7) * 43758.5453
    return v - Math.floor(v)
}

function hash2D(ix: number, iy: number): number {
    const v = Math.sin(ix * 127.1 + iy * 311.7) * 43758.5453123
    return v - Math.floor(v)
}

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
    const c = Math.max(0, Math.min(1, v))
    return c * c * (3 - 2 * c)
}

function targetIngest(i: number, p: Particle, t: number, w: number, h: number, reducedMotion: boolean): TargetState {
    const channel = i % 4
    let snap = false
    if (!reducedMotion) {
        const chokeBoost = Math.exp(-Math.pow((p.u - 0.5) / 0.14, 2)) * 0.065
        const flowNoise = noise2D((p.x / Math.max(1, w)) * 3.2 + t * 0.25, (p.y / Math.max(1, h)) * 3.2 - t * 0.2)
        const velocity = Math.max(0.03, 0.072 + seeded(i, 1) * 0.032 + chokeBoost + flowNoise * 0.042)
        p.u += velocity * 0.016
        if (p.u >= 1) {
            p.u -= 1
            snap = true
        }
    }

    const u = p.u
    const x = w * (0.04 + u * 0.92)
    const stageCy = h * 0.37
    const spreadY = h * 0.27
    const startY = (seeded(i, 3) * 2 - 1) * spreadY
    const chokeY = (seeded(i, 4) * 2 - 1) * (h * 0.028)
    const laneY = CHANNEL_OFFSETS[channel] * spreadY + (seeded(i, 5) - 0.5) * (h * 0.03)

    const baseY =
        u < 0.5
            ? stageCy + startY * (1 - smoothstep(u / 0.5)) + chokeY * smoothstep(u / 0.5)
            : stageCy + chokeY * (1 - smoothstep((u - 0.5) / 0.5)) + laneY * smoothstep((u - 0.5) / 0.5)

    const choke = Math.exp(-Math.pow((u - 0.5) / 0.12, 2))
    const curl =
        noise2D(u * 4.5 - t * 0.35, (baseY / Math.max(1, h)) * 4 + channel * 1.7) * (1 - choke) * (u < 0.5 ? 24 : 11)
    const fade = Math.min(1, u * 6) * Math.min(1, (1 - u) * 6)
    const sorted = smoothstep((u - 0.5) / 0.35)

    return {
        x,
        y: baseY + curl,
        size: 2.6 + choke * 1.4 + sorted * 0.5,
        alpha: (0.45 + choke * 0.42 + sorted * 0.32) * fade,
        colorIdx: channel,
        snap,
    }
}

function targetQuery(i: number, t: number, w: number, h: number): TargetState {
    const cols = 40
    const rows = Math.ceil(PARTICLE_COUNT / cols)
    const col = i % cols
    const row = Math.floor(i / cols)
    const marginX = w * 0.06
    const topY = h * 0.1
    const gridH = h * 0.54
    const gx = marginX + (col / (cols - 1)) * (w - marginX * 2)
    const gy = topY + (row / Math.max(1, rows - 1)) * gridH

    const lensX = w * (0.5 + Math.sin(t * 0.48) * 0.32)
    const lensY = topY + gridH * (0.5 + Math.cos(t * 0.36) * 0.28)
    const lensR = Math.min(w, h) * 0.24
    const dx = gx - lensX
    const dy = gy - lensY
    const dist = Math.hypot(dx, dy)
    const inLens = Math.exp(-Math.pow(dist / lensR, 2.2))

    const clusterVal = noise2D(gx * 0.012, gy * 0.012 + 1.2)
    const isSignal = clusterVal > 0.2
    const bulge = dist > 0.5 ? inLens * Math.min(1, dist / (lensR * 0.45)) * 12 : 0

    return {
        x: dist > 0.5 ? gx + (dx / dist) * bulge : gx,
        y: dist > 0.5 ? gy + (dy / dist) * bulge : gy,
        size: inLens > 0.35 && isSignal ? 5.5 : inLens > 0.22 ? 3.5 : 2.3,
        alpha: isSignal ? 0.16 + inLens * 0.82 : 0.1 + inLens * 0.24,
        colorIdx: inLens > 0.3 && isSignal ? (clusterVal > 0.48 ? 0 : clusterVal > 0.34 ? 1 : 3) : -1,
    }
}

function targetInbox(i: number, t: number, w: number, h: number, reducedMotion: boolean): TargetState {
    const rowColors = [0, 1, 3]
    const rowY = [h * 0.18, h * 0.37, h * 0.56]
    const cycle = reducedMotion ? 3.5 : (t * 0.22) % 4.4
    const row = i % 3
    const local = Math.floor(i / 3)
    const s = smoothstep(Math.max(0, Math.min(1, cycle - row * 0.95)))
    const clusterX = w * 0.2
    const cardX = w * 0.46
    const cardW = Math.min(460, w * 0.44)
    const cardH = Math.min(72, h * 0.13)
    const cy = rowY[row]
    const yTop = cy - cardH / 2

    if (local < 95) {
        const ang = seeded(i, 1) * Math.PI * 2 + t * 0.32
        const rad = Math.sqrt(seeded(i, 2)) * (Math.min(40, h * 0.065) * (1 - s * 0.18))
        return {
            x: clusterX + Math.cos(ang) * rad,
            y: cy + Math.sin(ang) * rad,
            size: 3.0,
            alpha: 0.25 + (1 - rad / 42) * 0.68,
            colorIdx: rowColors[row],
        }
    }

    if (local < 119) {
        const frac = (local - 95) / 23
        const lit = frac <= s
        return {
            x: clusterX + 46 + frac * (cardX - clusterX - 58),
            y: cy,
            size: lit ? 3.4 : 2.2,
            alpha: lit ? 0.88 : 0.12,
            colorIdx: lit ? rowColors[row] : -1,
        }
    }

    const cardLocal = local - 119
    if (cardLocal < 110) {
        const isBottom = cardLocal >= 55
        const col = cardLocal % 55
        const frac = col / 54
        const revealed = frac <= s
        return {
            x: cardX + frac * cardW,
            y: isBottom ? yTop + cardH : yTop,
            size: revealed ? 2.4 : 2,
            alpha: revealed ? 0.42 : 0.08,
            colorIdx: revealed ? rowColors[row] : -1,
        }
    }
    if (cardLocal < 134) {
        const idx = cardLocal - 110
        const c = idx % 2
        const r = Math.floor(idx / 2)
        return {
            x: cardX + 12 + c * 6,
            y: yTop + 10 + (r / 11) * (cardH - 20),
            size: 3.4,
            alpha: s > 0.08 ? s * 0.94 : 0.05,
            colorIdx: rowColors[row],
        }
    }
    const textIdx = cardLocal - 134
    const isLine2 = textIdx >= 42
    const c = isLine2 ? textIdx - 42 : textIdx
    const maxCols = isLine2 ? 36 : 42
    const frac = c / Math.max(1, maxCols - 1)
    const lengthScale = isLine2 ? 0.62 - row * 0.08 : 0.86 - row * 0.12
    const visible = frac <= (isLine2 ? Math.max(0, (s - 0.18) / 0.82) : s)
    return {
        x: cardX + 30 + frac * (cardW - 48) * lengthScale,
        y: yTop + (isLine2 ? cardH * 0.66 : cardH * 0.34),
        size: isLine2 ? 2.6 : 3.4,
        alpha: visible ? (isLine2 ? 0.38 : 0.82) * s : 0.04,
        colorIdx: -1,
    }
}

function targetDrive(i: number, t: number, w: number, h: number, reducedMotion: boolean): TargetState {
    const p = reducedMotion ? 1 : Math.min(1, (t * 0.24) % 1.35)
    const topY = h * 0.14
    const stageH = h * 0.46

    if (i < 480) {
        const cols = 24
        const rows = 20
        const c = i % cols
        const r = Math.floor(i / cols)
        const gx0 = w * 0.08
        const gridW = w * 0.38
        const lit = c + r * 0.18 < p * cols
        return {
            x: gx0 + (c / (cols - 1)) * gridW,
            y: topY + (r / (rows - 1)) * stageH,
            size: lit ? 4.2 : 2.4,
            alpha: lit ? 0.88 : 0.14,
            colorIdx: lit ? 0 : -1,
        }
    }

    const idx = i - 480
    const x0 = w * 0.54
    const xW = w * 0.38
    const baseY = topY + stageH

    if (idx < 140) {
        const frac = idx / 139
        const revealed = frac <= p
        const lift = frac > 0.32 ? smoothstep((frac - 0.32) / 0.58) * (stageH * 0.86) : 0
        return {
            x: x0 + frac * xW,
            y: baseY - lift + Math.sin(frac * 10) * 3.5,
            size: frac > 0.32 ? 4.0 : 2.8,
            alpha: revealed ? (frac > 0.32 ? 0.94 : 0.48) : 0.1,
            colorIdx: frac > 0.32 && revealed ? 3 : -1,
        }
    }

    const fillIdx = idx - 140
    const frac = seeded(fillIdx, 7)
    const revealed = frac <= p
    const lift = frac > 0.32 ? smoothstep((frac - 0.32) / 0.58) * (stageH * 0.86) : 0
    const curveY = baseY - lift
    const y = curveY + 10 + seeded(fillIdx, 8) * Math.max(0, baseY - curveY - 10)
    return {
        x: x0 + frac * xW,
        y,
        size: 2.2,
        alpha: revealed && frac > 0.32 ? 0.18 : 0.03,
        colorIdx: 3,
    }
}

function targetLanding(i: number, t: number, w: number, h: number): TargetState {
    const bx = seeded(i, 11) * w
    const by = seeded(i, 12) * h
    const dx = noise2D(bx * 0.004 + t * 0.08, by * 0.004) * 28
    const dy = noise2D(bx * 0.004, by * 0.004 - t * 0.08) * 28
    const accent = i % 9 === 0 ? i % 4 : -1
    return {
        x: bx + dx,
        y: by + dy,
        size: accent >= 0 ? 3.2 : 2.2,
        alpha: accent >= 0 ? 0.34 : 0.14,
        colorIdx: accent,
    }
}

export function Explore2SceneCanvas({ scene }: { scene: Explore2SceneKind }): JSX.Element {
    const canvasRef = useRef<HTMLCanvasElement | null>(null)
    const sceneRef = useRef<Explore2SceneKind>(scene)
    sceneRef.current = scene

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
        let width = window.innerWidth
        let height = window.innerHeight
        let rafId = 0
        let t = 0

        const particles: Particle[] = Array.from({ length: PARTICLE_COUNT }, (_, i) => {
            const u = seeded(i, 2)
            return {
                x: width * (0.04 + u * 0.92),
                y: height * 0.37,
                size: 2.5,
                alpha: 0.4,
                colorIdx: i % 4,
                u,
            }
        })

        const resize = (): void => {
            width = window.innerWidth
            height = window.innerHeight
            const dpr = Math.min(window.devicePixelRatio || 1, 2)
            canvas.width = Math.floor(width * dpr)
            canvas.height = Math.floor(height * dpr)
            canvas.style.width = `${width}px`
            canvas.style.height = `${height}px`
            ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
        }

        const draw = (): void => {
            ctx.clearRect(0, 0, width, height)
            const styles = getComputedStyle(canvas)
            const fg = styles.getPropertyValue('--foreground').trim() || 'currentColor'
            const primary = styles.getPropertyValue('--primary').trim() || fg
            const palette: Palette = {
                fg,
                primary,
                info: styles.getPropertyValue('--info-foreground').trim() || primary,
                destructive: styles.getPropertyValue('--destructive-foreground').trim() || primary,
                success: styles.getPropertyValue('--success-foreground').trim() || primary,
            }
            const colors = [palette.primary, palette.info, palette.destructive, palette.success]
            const active = sceneRef.current

            for (let i = 0; i < PARTICLE_COUNT; i++) {
                const p = particles[i]
                let target: TargetState
                switch (active) {
                    case 'ingest':
                        target = targetIngest(i, p, t, width, height, reducedMotion)
                        break
                    case 'query':
                        target = targetQuery(i, t, width, height)
                        break
                    case 'inbox':
                        target = targetInbox(i, t, width, height, reducedMotion)
                        break
                    case 'drive':
                        target = targetDrive(i, t, width, height, reducedMotion)
                        break
                    case 'landing':
                        target = targetLanding(i, t, width, height)
                        break
                }

                const lerp = reducedMotion || target.snap ? 1 : 0.095
                p.x += (target.x - p.x) * lerp
                p.y += (target.y - p.y) * lerp
                p.size += (target.size - p.size) * lerp
                p.alpha += (target.alpha - p.alpha) * lerp
                p.colorIdx = target.colorIdx

                if (p.alpha <= 0.015) {
                    continue
                }
                ctx.fillStyle = p.colorIdx >= 0 ? colors[p.colorIdx % colors.length] : palette.fg
                ctx.globalAlpha = Math.max(0, Math.min(1, p.alpha))
                ctx.beginPath()
                ctx.arc(p.x, p.y, p.size * 0.5, 0, Math.PI * 2)
                ctx.fill()
            }
            ctx.globalAlpha = 1
        }

        resize()
        window.addEventListener('resize', resize)

        if (reducedMotion) {
            draw()
        } else {
            const tick = (): void => {
                t += 0.016
                draw()
                rafId = window.requestAnimationFrame(tick)
            }
            rafId = window.requestAnimationFrame(tick)
        }

        return () => {
            window.removeEventListener('resize', resize)
            if (rafId) {
                window.cancelAnimationFrame(rafId)
            }
        }
    }, [])

    return <canvas ref={canvasRef} aria-hidden="true" className="fixed inset-0 pointer-events-none" />
}
