import { useEffect, useRef } from 'react'

// Ordered 4x4 Bayer matrix for a subtle dithered wave band across the background.
const BAYER_4X4 = [
    [0, 8, 2, 10],
    [12, 4, 14, 6],
    [3, 11, 1, 9],
    [15, 7, 13, 5],
]

export function ExploreBackdropCanvas({ stepIndex }: { stepIndex: number }): JSX.Element {
    const canvasRef = useRef<HTMLCanvasElement | null>(null)
    const stepRef = useRef<number>(stepIndex)
    stepRef.current = stepIndex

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
        let rafId = 0
        let width = 0
        let height = 0
        let dpr = 1
        let phase = 0
        let smoothStep = stepRef.current

        const resize = (): void => {
            dpr = Math.min(window.devicePixelRatio || 1, 2)
            width = window.innerWidth
            height = window.innerHeight
            canvas.width = Math.floor(width * dpr)
            canvas.height = Math.floor(height * dpr)
            canvas.style.width = `${width}px`
            canvas.style.height = `${height}px`
            ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
        }

        const draw = (t: number): void => {
            const styles = getComputedStyle(canvas)
            const fgColor = styles.getPropertyValue('--foreground').trim() || 'currentColor'
            const borderColor = styles.getPropertyValue('--border').trim() || fgColor

            ctx.clearRect(0, 0, width, height)

            // Faint architectural grid hairlines framing the viewport.
            ctx.save()
            ctx.strokeStyle = borderColor
            ctx.globalAlpha = 0.22
            ctx.lineWidth = 1
            ctx.setLineDash([4, 6])
            const cols = 4
            for (let i = 1; i < cols; i++) {
                const x = Math.round((width / cols) * i) + 0.5
                ctx.beginPath()
                ctx.moveTo(x, 0)
                ctx.lineTo(x, height)
                ctx.stroke()
            }
            const rows = 3
            for (let j = 1; j < rows; j++) {
                const y = Math.round((height / rows) * j) + 0.5
                ctx.beginPath()
                ctx.moveTo(0, y)
                ctx.lineTo(width, y)
                ctx.stroke()
            }
            ctx.restore()

            smoothStep += (stepRef.current - smoothStep) * 0.05

            const cell = 10
            const colsCount = Math.ceil(width / cell)
            const rowsCount = Math.ceil(height / cell)
            const centerY = height * (0.56 - smoothStep * 0.025)

            ctx.fillStyle = fgColor

            for (let gy = 0; gy < rowsCount; gy++) {
                const py = gy * cell
                for (let gx = 0; gx < colsCount; gx++) {
                    const px = gx * cell
                    const nx = px / width

                    const ridgeA =
                        Math.sin(nx * 5.2 + t * 0.45 + smoothStep * 0.8) * 68 + Math.cos(nx * 9.5 - t * 0.3) * 28
                    const ridgeB = Math.sin(nx * 3.1 - t * 0.25 + 1.7) * 52

                    const dist = Math.abs(py - (centerY + ridgeA * 0.7 + ridgeB * 0.4))
                    const band = Math.max(0, 1 - dist / 155)
                    const intensity = band * band * 0.85

                    const threshold = (BAYER_4X4[gy & 3][gx & 3] + 0.5) / 16
                    if (intensity > threshold) {
                        ctx.globalAlpha = 0.08 + intensity * 0.14
                        ctx.beginPath()
                        ctx.arc(px + 2, py + 2, 2, 0, Math.PI * 2)
                        ctx.fill()
                    }
                }
            }
            ctx.globalAlpha = 1
        }

        resize()
        window.addEventListener('resize', resize)

        if (reducedMotion) {
            draw(0)
        } else {
            const tick = (): void => {
                phase += 0.016
                draw(phase)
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
