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
    const n = a + (b - a) * ux + (c - a) * uy + (a - b - c + d) * ux * uy
    return n * 2 - 1
}

function smoothstep(v: number): number {
    const clamped = Math.max(0, Math.min(1, v))
    return clamped * clamped * (3 - 2 * clamped)
}

function ingestPositionForU(i: number, u: number, t: number): Omit<Particle, 'u'> {
    const channel = i % CHANNEL_COUNT
    const x = -1.16 + u * 2.32
    const startY = (seeded(i, 3) * 2 - 1) * 0.86
    const chokeY = (seeded(i, 4) * 2 - 1) * 0.065
    const targetChannelY = CHANNEL_Y[channel]
    const laneJitter = (seeded(i, 5) - 0.5) * 0.075

    // Explicit chokepoint at u = 0.5 where mixed streams compress and sort into 4 channels.
    let baseY = 0
    if (u < 0.5) {
        const p = smoothstep(u / 0.5)
        baseY = startY * (1 - p) + chokeY * p
    } else {
        const p = smoothstep((u - 0.5) / 0.5)
        baseY = chokeY * (1 - p) + (targetChannelY + laneJitter) * p
    }

    // Perlin-like lateral drift that dances softly on both sides and tightens to zero at the chokepoint.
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

function targetForParticle(kind: ExploreVisualKind, i: number, t: number, u: number): Omit<Particle, 'u'> {
    if (kind === 'ingest') {
        return ingestPositionForU(i, u, t)
    }

    if (kind === 'query') {
        // Exact spotlight query lens over a crisp dot-matrix field (no drawn ring, pure optical reveal).
        const cols = 48
        const rows = Math.ceil(PARTICLE_COUNT / cols)
        const col = i % cols
        const row = Math.floor(i / cols)
        const gx = -1.1 + (col / (cols - 1)) * 2.2
        const gy = -0.84 + (row / Math.max(1, rows - 1)) * 1.68

        const lensX = Math.sin(t * 0.48) * 0.66
        const lensY = Math.cos(t * 0.36) * 0.42
        const dist = Math.hypot((gx - lensX) * 0.95, gy - lensY)
        const inLens = Math.exp(-Math.pow(dist / 0.56, 2.2))

        const clusterVal = noise2D(gx * 3.2 + 2.4, gy * 2.4 + 1.2)
        const isSignal = clusterVal > 0.22
        const signalChannel = clusterVal > 0.48 ? 0 : clusterVal > 0.34 ? 1 : 3

        return {
            x: gx,
            y: gy,
            z: 0,
            size: inLens > 0.35 && isSignal ? 4 : inLens > 0.25 ? 3 : 2,
            channel: inLens > 0.3 && isSignal ? signalChannel : -1,
            alpha: isSignal ? 0.16 + inLens * 0.82 : 0.1 + inLens * 0.2,
        }
    }

    if (kind === 'inbox') {
        if (i < 180) {
            const progress = (seeded(i, 4) + t * 0.2) % 1
            const targetBand = i % 3
            const targetY = -0.52 + targetBand * 0.52
            const x = -1.2 + progress * 0.62
            const y = targetY + Math.sin(progress * 5 + i) * 0.06 * (1 - progress)
            return { x, y, z: 0, size: 2.3, channel: targetBand === 0 ? 0 : -1, alpha: 0.35 + progress * 0.4 }
        }
        const idx = i - 180
        const band = idx % 3
        const local = Math.floor(idx / 3)
        const cols = 52
        const cx = local % cols
        const cy = Math.floor(local / cols)
        const bandY = -0.52 + band * 0.52
        const x = -0.46 + (cx / (cols - 1)) * 1.56
        const y = bandY + (cy - 2) * 0.055
        const isPriorityDot = cx < 4
        return {
            x,
            y,
            z: band === 0 ? 0.2 : 0,
            size: isPriorityDot ? 3.2 : 2.3,
            channel: band === 0 || isPriorityDot ? 0 : -1,
            alpha: band === 0 ? 0.85 : 0.48,
        }
    }

    // 'drive': Calm closed self-driving orbital loop.
    const baseAngle = (i / PARTICLE_COUNT) * Math.PI * 2
    const streamAngle = baseAngle + t * 0.38
    const band = ((i % 13) - 6) * 0.032
    const rx = (0.98 + band) * Math.cos(streamAngle)
    const ry = (0.58 + band * 0.85) * Math.sin(streamAngle)
    const pulseWave = Math.sin(baseAngle * 3 - t * 1.8)
    const isPulse = pulseWave > 0.62
    return {
        x: rx,
        y: ry,
        z: isPulse ? 0.3 : 0,
        size: isPulse ? 3.4 : 2.3,
        channel: isPulse ? 0 : -1,
        alpha: isPulse ? 0.92 : 0.45,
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
        const current: Particle[] = Array.from({ length: PARTICLE_COUNT }, (_, i) => {
            const initialU = seeded(i, 2)
            return { ...targetForParticle(kindRef.current, i, 0, initialU), u: initialU }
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
            const info = styles.getPropertyValue('--info-foreground').trim() || primary
            const success = styles.getPropertyValue('--success-foreground').trim() || primary
            const destructive = styles.getPropertyValue('--destructive-foreground').trim() || primary

            const channelColors = [primary, info, destructive, success]
            const scaleX = w * 0.42
            const scaleY = h * 0.44
            const cx = w * 0.5
            const cy = h * 0.5
            const activeKind = kindRef.current

            // Exact pixel-grid spotlight query lens for Step 2.
            if (activeKind === 'query') {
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

                        // Convex magnifying-glass bulge pushing dots smoothly outward inside the lens.
                        const bulge = dist > 0.5 ? inLens * Math.min(1, dist / (lensR * 0.45)) * 8.5 : 0
                        const px = dist > 0.5 ? gx + (dx / dist) * bulge : gx
                        const py = dist > 0.5 ? gy + (dy / dist) * bulge : gy

                        const sz = inLens > 0.35 && isSignal ? 4.5 : inLens > 0.22 ? 3 : 2
                        ctx.fillStyle =
                            inLens > 0.3 && isSignal
                                ? clusterVal > 0.48
                                    ? primary
                                    : clusterVal > 0.34
                                      ? info
                                      : success
                                : fg
                        ctx.globalAlpha = isSignal ? 0.16 + inLens * 0.82 : 0.1 + inLens * 0.24
                        ctx.fillRect(Math.round(px - sz / 2), Math.round(py - sz / 2), sz, sz)
                    }
                }
                ctx.globalAlpha = 1
                return
            }

            // Subtle gravitational-lens background dot lattice for Ingest.
            if (activeKind === 'ingest') {
                const spacing = 18
                const wellR = Math.min(w, h) * 0.46
                ctx.fillStyle = fg
                for (let gy = spacing; gy < h; gy += spacing) {
                    for (let gx = spacing; gx < w; gx += spacing) {
                        const dx = gx - cx
                        const dy = gy - cy
                        const dist = Math.hypot(dx, dy)
                        const pull = Math.exp(-Math.pow(dist / wellR, 1.6)) * 14
                        const angle = Math.atan2(dy, dx)
                        const r = Math.max(10, dist - pull)
                        const px = cx + Math.cos(angle) * r
                        const py = cy + Math.sin(angle) * r
                        ctx.globalAlpha = 0.06
                        ctx.fillRect(Math.round(px), Math.round(py), 2, 2)
                    }
                }
            }

            // Update particle positions with Perlin-like velocity variation through the central chokepoint.
            for (let i = 0; i < PARTICLE_COUNT; i++) {
                const p = current[i]
                let wrapped = false
                if (activeKind === 'ingest' && !reducedMotion) {
                    const chokeBoost = Math.exp(-Math.pow((p.u - 0.5) / 0.14, 2)) * 0.065
                    const flowNoise = noise2D(p.x * 1.6 + t * 0.25, p.y * 1.8 - t * 0.2)
                    const baseSpeed = 0.075 + seeded(i, 1) * 0.035
                    const velocity = Math.max(0.03, baseSpeed + chokeBoost + flowNoise * 0.045)
                    p.u += velocity * 0.016
                    if (p.u >= 1) {
                        p.u -= 1
                        wrapped = true
                    }
                }
                const target = targetForParticle(activeKind, i, t, p.u)
                if (activeKind === 'inbox' && i < 180 && target.x < p.x - 0.45) {
                    wrapped = true
                }
                const lerp = reducedMotion || wrapped ? 1 : 0.14

                p.x += (target.x - p.x) * lerp
                p.y += (target.y - p.y) * lerp
                p.z += (target.z - p.z) * lerp
                p.size += (target.size - p.size) * lerp
                p.channel = target.channel
                p.alpha += (target.alpha - p.alpha) * lerp
            }

            // Draw particles.
            for (let i = 0; i < PARTICLE_COUNT; i++) {
                const p = current[i]
                const perspective = 3.2 / (3.2 - p.z * 0.65)
                const sx = cx + p.x * scaleX * perspective
                const sy = cy + p.y * scaleY * perspective
                const sz = Math.max(2, Math.round(p.size * perspective))

                ctx.fillStyle = p.channel >= 0 ? channelColors[p.channel % channelColors.length] : fg
                ctx.globalAlpha = Math.max(0, Math.min(1, p.alpha))
                ctx.fillRect(Math.round(sx - sz / 2), Math.round(sy - sz / 2), sz, sz)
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
