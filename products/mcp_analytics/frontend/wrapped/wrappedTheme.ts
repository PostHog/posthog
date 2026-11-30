import { ComponentType } from 'react'

import { colors } from '@posthog/brand/colors'
import * as campfirePng from '@posthog/brand/hoggies/png/campfire-cowboy'
import * as coffeeCupPng from '@posthog/brand/hoggies/png/coffee-cup'
import * as constructionPng from '@posthog/brand/hoggies/png/construction-1'
import * as coolCarPng from '@posthog/brand/hoggies/png/cool-car'
import * as djPng from '@posthog/brand/hoggies/png/dj'
import * as doctorPng from '@posthog/brand/hoggies/png/doctor-1'
import * as evelPng from '@posthog/brand/hoggies/png/evel'
import * as gladiatorPng from '@posthog/brand/hoggies/png/gladiator-2'
import * as hootPng from '@posthog/brand/hoggies/png/hoot'
import * as hourglassPng from '@posthog/brand/hoggies/png/hourglass'
import * as ipadPng from '@posthog/brand/hoggies/png/ipad'
import * as maestroPng from '@posthog/brand/hoggies/png/maestro'
import * as marathonPng from '@posthog/brand/hoggies/png/marathon'
import * as panicPng from '@posthog/brand/hoggies/png/panic'
import * as partyPng from '@posthog/brand/hoggies/png/party'
import * as phoneCallPng from '@posthog/brand/hoggies/png/phone-call'
import * as robotPng from '@posthog/brand/hoggies/png/robot'
import * as rocketPng from '@posthog/brand/hoggies/png/rocket'
import * as scientistPng from '@posthog/brand/hoggies/png/scientist'
import * as sleepyPng from '@posthog/brand/hoggies/png/sleepy'
import * as starPng from '@posthog/brand/hoggies/png/star'
import * as superheroPng from '@posthog/brand/hoggies/png/superhero'
import * as transformerPng from '@posthog/brand/hoggies/png/transformer'
import * as workmaxxingPng from '@posthog/brand/hoggies/png/workmaxxing'

import { HoggiePngProps, pngHoggie } from 'lib/brand/hoggies'

import type { ArchetypeEnumApi } from '../generated/api.schemas'
import type { DayPart, ReliabilityTier, SpeedTier, WrappedCardKey } from './storyCards'

type Hoggie = ComponentType<HoggiePngProps>

export interface WrappedCardTheme {
    background: string
    hoggie: Hoggie
}

// Each card is one solid brand color, the same in light and dark mode. Only these shades keep white text readable
// (4.5:1 or better, darker coral 4.46:1), so the light brand colors (green, teal, lime, lemon, yellow) never fill
// a card.
const GROUNDS = {
    cobalt: colors.cobalt.core,
    deepCobalt: colors.cobalt.darker,
    violet: colors.violet.core,
    deepViolet: colors.violet.darker,
    purple: colors.purple.core,
    deepPurple: colors.purple.darker,
    blue: colors.blue.darker,
    coral: colors.coral.darker,
} as const

const hoggies = {
    party: pngHoggie(partyPng),
    phoneCall: pngHoggie(phoneCallPng),
    dj: pngHoggie(djPng),
    ipad: pngHoggie(ipadPng),
    scientist: pngHoggie(scientistPng),
    robot: pngHoggie(robotPng),
    coffeeCup: pngHoggie(coffeeCupPng),
    workmaxxing: pngHoggie(workmaxxingPng),
    campfire: pngHoggie(campfirePng),
    sleepy: pngHoggie(sleepyPng),
    doctor: pngHoggie(doctorPng),
    construction: pngHoggie(constructionPng),
    panic: pngHoggie(panicPng),
    marathon: pngHoggie(marathonPng),
    coolCar: pngHoggie(coolCarPng),
    hourglass: pngHoggie(hourglassPng),
    star: pngHoggie(starPng),
    transformer: pngHoggie(transformerPng),
    hoot: pngHoggie(hootPng),
    gladiator: pngHoggie(gladiatorPng),
    evel: pngHoggie(evelPng),
    rocket: pngHoggie(rocketPng),
    superhero: pngHoggie(superheroPng),
    maestro: pngHoggie(maestroPng),
}

// These hedgehogs' art runs to the edge of the image, so the card's edge would cut them off in the corner.
const EDGE_TO_EDGE_HOGGIES: ReadonlySet<Hoggie> = new Set([
    hoggies.campfire,
    hoggies.sleepy,
    hoggies.construction,
    hoggies.marathon,
    hoggies.coolCar,
])

export function hoggieReachesEdge(hoggie: Hoggie): boolean {
    return EDGE_TO_EDGE_HOGGIES.has(hoggie)
}

// A card whose data has a mood (time of day, error rate, response time, personality) takes its color from the
// data, so the same card reads differently for different servers.

/** The sky at the busiest hour: a red sunrise, a blue day, a purple evening or a deep blue night. */
export const RUSH_HOUR_THEMES: Record<DayPart, WrappedCardTheme> = {
    morning: {
        background: GROUNDS.coral,
        hoggie: hoggies.coffeeCup,
    },
    day: {
        background: GROUNDS.blue,
        hoggie: hoggies.workmaxxing,
    },
    evening: {
        background: GROUNDS.purple,
        hoggie: hoggies.campfire,
    },
    night: {
        background: GROUNDS.deepCobalt,
        // The agents worked the night shift while you slept. Not the owl, which the Night Owl personality shows.
        hoggie: hoggies.sleepy,
    },
}

/** Violet for a healthy year, deep purple for a bumpy one, red for a rough one. */
export const RELIABILITY_THEMES: Record<ReliabilityTier, WrappedCardTheme> = {
    healthy: {
        background: GROUNDS.violet,
        // A clean bill of health. Not the superhero: the Superhero personality needs a healthy year, so it
        // would show the same hedgehog twice.
        hoggie: hoggies.doctor,
    },
    bumpy: {
        background: GROUNDS.deepPurple,
        hoggie: hoggies.construction,
    },
    rough: {
        background: GROUNDS.coral,
        hoggie: hoggies.panic,
    },
}

/** Bright blue for quick answers, a calmer blue for steady ones, deep violet for slow ones. */
export const SPEED_THEMES: Record<SpeedTier, WrappedCardTheme> = {
    fast: {
        background: GROUNDS.cobalt,
        hoggie: hoggies.marathon,
    },
    steady: {
        background: GROUNDS.blue,
        hoggie: hoggies.coolCar,
    },
    slow: {
        background: GROUNDS.deepViolet,
        hoggie: hoggies.hourglass,
    },
}

export const ARCHETYPE_HOGGIES: Record<ArchetypeEnumApi, Hoggie> = {
    one_hit_wonder: hoggies.star,
    // One machine that turns into whatever the job needs.
    swiss_army_knife: hoggies.transformer,
    night_owl: hoggies.hoot,
    weekend_warrior: hoggies.gladiator,
    speed_demon: hoggies.evel,
    rocket: hoggies.rocket,
    superhero: hoggies.superhero,
    all_rounder: hoggies.maestro,
}

// Each personality's color sets off its hedgehog: the superhero's cape, the night sky the owl and the rocket fly in.
const ARCHETYPE_COLORS: Record<ArchetypeEnumApi, string> = {
    one_hit_wonder: GROUNDS.purple,
    swiss_army_knife: GROUNDS.cobalt,
    night_owl: GROUNDS.deepCobalt,
    weekend_warrior: GROUNDS.blue,
    speed_demon: GROUNDS.coral,
    rocket: GROUNDS.deepViolet,
    superhero: GROUNDS.deepPurple,
    all_rounder: GROUNDS.violet,
}

/** The personality reveal, in the personality's color. */
export function archetypeTheme(archetype: ArchetypeEnumApi): WrappedCardTheme {
    return {
        background: ARCHETYPE_COLORS[archetype],
        hoggie: ARCHETYPE_HOGGIES[archetype],
    }
}

/** The poster, in the intro card's violet so the story ends the way it opens, with the personality's hedgehog. */
export function shareTheme(archetype: ArchetypeEnumApi): WrappedCardTheme {
    return {
        background: GROUNDS.violet,
        hoggie: ARCHETYPE_HOGGIES[archetype],
    }
}

/** The theme for each card when it has no data of its own to pick one, and for the cards with one subject. */
export const CARD_THEMES: Record<WrappedCardKey, WrappedCardTheme> = {
    intro: {
        background: GROUNDS.violet,
        hoggie: hoggies.party,
    },
    tool_calls: {
        background: GROUNDS.blue,
        hoggie: hoggies.phoneCall,
    },
    // The most-called tool is the year's top track, so the DJ plays it.
    top_tools: {
        background: GROUNDS.cobalt,
        hoggie: hoggies.dj,
    },
    apps: {
        background: GROUNDS.purple,
        hoggie: hoggies.ipad,
    },
    labs: {
        background: GROUNDS.coral,
        hoggie: hoggies.scientist,
    },
    models: {
        background: GROUNDS.deepViolet,
        hoggie: hoggies.robot,
    },
    rush_hour: RUSH_HOUR_THEMES.evening,
    reliability: RELIABILITY_THEMES.healthy,
    speed: SPEED_THEMES.fast,
    archetype: archetypeTheme('all_rounder'),
    share: shareTheme('all_rounder'),
}
