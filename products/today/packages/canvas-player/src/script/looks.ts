import { mixColor } from '../color'
import { lerp } from '../easing'
import { GROUND_Y, INK_DARK, INK_LIGHT, PROFILE_POINTS, seeded } from './kit'
import type { ScriptScene } from './types'

/** Everything a scene shares with its neighbours and that therefore blends during travel. */
export interface Look {
    sky: string
    ground: string
    land: string
    ink: string
    sunX: number
    sunY: number
    sunRadius: number
    sunFill: string
    halo: string
    /** 0 by day, 1 on a clear night. */
    stars: number
    /** Height of the land at evenly spaced points across the frame. */
    profile: number[]
}

export const profile = (heightAt: (u: number, index: number) => number): number[] =>
    Array.from({ length: PROFILE_POINTS }, (_, index) => heightAt(index / (PROFILE_POINTS - 1), index))

export const flat = (): number[] => profile(() => GROUND_Y + 40)

export const hills = (seed: number, base: number, amplitude: number): number[] => {
    const random = seeded(seed)
    const a = random() * 6
    const b = random() * 6
    return profile((u) => base - amplitude * (0.65 * Math.sin(u * 5.3 + a) + 0.35 * Math.sin(u * 11.7 + b)))
}

export const jagged = (seed: number, base: number, amplitude: number): number[] => {
    const random = seeded(seed)
    return profile(
        (u, index) => base - amplitude * (0.5 * Math.sin(u * 4.1 + seed) + (index % 2 ? 0.2 : 0.75) * random())
    )
}

/** The ridge is the data: each value becomes a height, so the land itself is the chart. */
export function ridgeProfile(values: number[]): number[] {
    if (values.length === 0) {
        return hills(1, 900, 120)
    }
    const high = Math.max(...values)
    const low = Math.min(...values) * 0.7
    const span = high - low || 1
    return profile((u) => {
        const position = u * (values.length - 1)
        const index = Math.min(values.length - 1, Math.floor(position))
        const next = Math.min(values.length - 1, index + 1)
        return 1010 - 370 * ((lerp(values[index], values[next], position - index) - low) / span)
    })
}

export function profileAt(heights: number[], u: number): number {
    const position = Math.min(1, Math.max(0, u)) * (heights.length - 1)
    const index = Math.min(heights.length - 2, Math.floor(position))
    return lerp(heights[index], heights[index + 1], position - index)
}

const DAY = { sunX: 900, sunY: 160, sunRadius: 96, halo: 'rgba(255, 243, 207, 0.45)', stars: 0, ink: INK_DARK }
const NIGHT = {
    sunX: 952,
    sunY: 190,
    sunRadius: 76,
    sunFill: '#fdf6d3',
    halo: 'rgba(253, 246, 211, 0)',
    ink: INK_LIGHT,
}

export function lookFor(scene: ScriptScene): Look {
    switch (scene.type) {
        case 'ridge': {
            const values = scene.chart.kind === 'series' ? scene.chart.points.map((point) => point.value) : []
            return {
                ...DAY,
                sky: '#f3d5bf',
                ground: '#63866c',
                land: '#536f7a',
                sunFill: '#fff3cf',
                profile: ridgeProfile(values),
            }
        }
        case 'river':
            return {
                ...DAY,
                sky: '#d6e7ee',
                ground: '#6fae62',
                land: '#93cc6b',
                sunFill: '#fff3cf',
                profile: hills(7, 1040, 120),
            }
        case 'flags':
            return {
                ...DAY,
                sky: '#c4e4ef',
                ground: '#6fae62',
                land: '#a1d776',
                sunFill: '#fff3cf',
                profile: hills(11, 1200, 115),
            }
        case 'dunes':
            return {
                ...DAY,
                sky: '#f9c58d',
                ground: '#a2603c',
                land: '#e4b673',
                sunFill: '#fff0d0',
                sunX: 940,
                profile: hills(5, 545, 28),
            }
        case 'storm':
            return {
                ...DAY,
                sky: '#4b4c69',
                ground: '#3a3b56',
                land: '#2e2f46',
                ink: INK_LIGHT,
                sunFill: '#77789a',
                halo: 'rgba(160, 160, 200, 0.25)',
                sunX: 852,
                sunY: 468,
                sunRadius: 70,
                stars: 0.15,
                profile: jagged(3, 1090, 120),
            }
        case 'tide':
            return {
                ...DAY,
                sky: '#ef9f8a',
                ground: '#e6c9a0',
                land: '#e6c9a0',
                sunFill: '#fde3cf',
                sunX: 972,
                sunY: 388,
                sunRadius: 88,
                profile: flat(),
            }
        case 'fireflies':
            return {
                ...NIGHT,
                sky: '#4a3a7b',
                ground: '#24452f',
                land: '#33663f',
                sunFill: '#8f84ad',
                sunY: 608,
                stars: 0.5,
                profile: hills(13, 1265, 50),
            }
        case 'aurora':
            return {
                ...NIGHT,
                sky: '#0d1541',
                ground: '#dfe5f6',
                land: '#f1f5ff',
                sunY: 340,
                stars: 0.7,
                profile: hills(17, 1295, 45),
            }
        case 'constellation':
            return {
                ...NIGHT,
                sky: '#100d34',
                ground: '#1c1749',
                land: '#231d55',
                sunY: 160,
                stars: 1,
                profile: jagged(9, 1330, 80),
            }
    }
}

/** The look the walk opens with, before any landscape has risen. */
export const openingLook = (first: Look | undefined): Look => ({
    ...(first ?? { ...DAY, sky: '#f3d5bf', ground: '#63866c', land: '#63866c', sunFill: '#fff3cf' }),
    profile: flat(),
})

export function mixLook(from: Look, to: Look, progress: number): Look {
    if (from === to || progress <= 0) {
        return from
    }
    if (progress >= 1) {
        return to
    }
    return {
        sky: mixColor(from.sky, to.sky, progress),
        ground: mixColor(from.ground, to.ground, progress),
        land: mixColor(from.land, to.land, progress),
        ink: to.ink,
        sunX: lerp(from.sunX, to.sunX, progress),
        sunY: lerp(from.sunY, to.sunY, progress),
        sunRadius: lerp(from.sunRadius, to.sunRadius, progress),
        sunFill: mixColor(from.sunFill, to.sunFill, progress),
        halo: mixColor(from.halo, to.halo, progress),
        stars: lerp(from.stars, to.stars, progress),
        profile: from.profile.map((height, index) => lerp(height, to.profile[index], progress)),
    }
}
