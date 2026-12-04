import type { Script } from './types'

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']

const monthly = (values: number[], firstMonth = 0): { label: string; value: number }[] =>
    values.map((value, index) => ({ label: MONTHS[firstMonth + index], value }))

const sum = (values: number[]): number => values.reduce((total, value) => total + value, 0)

// Every figure below came out of a random number generator. None describes a real project.
const WEEKLY = [
    27_199, 26_125, 25_060, 19_566, 23_287, 26_750, 32_993, 31_078, 26_657, 28_682, 35_231, 20_394, 28_525, 30_211,
    25_948, 25_402, 27_105, 53_566, 28_200, 28_797, 29_582, 30_269, 34_222, 28_094, 22_271, 33_421, 37_166, 35_546,
    21_336, 19_080, 37_859, 20_084, 18_483, 37_460, 29_082, 28_278, 35_806, 31_102, 28_374, 37_256, 27_252, 20_993,
    24_443, 36_691, 23_330, 20_373, 19_081, 29_291,
]
const PEAK_WEEK = 17
const RIVER = [32_672, 31_492, 35_757, 36_065, 42_249, 41_659, 45_756, 61_011, 52_041, 52_893, 53_489]
const TIDE = [9989, 10_867, 11_727, 13_957, 14_785, 15_046, 16_607, 19_017, 19_347, 20_975, 22_521]
const FIREFLIES = [17_830, 24_854, 30_748, 41_849, 45_160, 53_398, 58_741, 73_056, 75_326, 86_211, 83_768]
const AURORA = [44_000, 44_000, 74_000, 99_000, 103_000, 153_000, 238_000, 307_000, 387_000, 552_000, 725_000]
const CONSTELLATION = [50_000, 100_000, 180_000, 360_000, 730_000, 1_220_000]

const weekly = WEEKLY.map((value, week) => {
    const start = new Date(Date.UTC(2026, 0, 1 + week * 7))
    return { label: `${MONTHS[start.getUTCMonth()]} ${start.getUTCDate()}`, value }
})

/** An invented year for Acmee, a made-up company, covering every landscape. Used by tests and previews. */
export const sampleScript: Script = {
    version: 1,
    year: 2026,
    intro: { text: "Hi, I'm Max! Let me walk you\nthrough Acmee's year 2026." },
    outro: {
        leadIn: { text: 'And that is the whole year.' },
        text: "That was Acmee's 2026.\nThank you for walking with me!",
        card: { title: 'That was', value: '2026', caption: 'See you next year.' },
    },
    scenes: [
        {
            type: 'ridge',
            product: 'web_analytics',
            headline: {
                label: 'Web analytics',
                value: sum(WEEKLY),
                format: 'compact',
                caption: 'pageviews from 380K visitors',
            },
            leadIn: { text: 'We set off at the lake.' },
            narration: [
                { text: "We start at dawn. This ridge is Acmee's year\non the web, one peak per week." },
                { text: '1.4 million pageviews, and the summit\nwas the week of April 30.' },
            ],
            chart: {
                kind: 'series',
                unit: 'pageviews per week',
                points: weekly,
                highlight: {
                    index: PEAK_WEEK,
                    label: `${weekly[PEAK_WEEK].label} · ${WEEKLY[PEAK_WEEK].toLocaleString('en-US')}`,
                },
            },
        },
        {
            type: 'river',
            product: 'product_analytics',
            headline: {
                label: 'Product analytics',
                value: 61_011,
                format: 'compact',
                caption: 'active people in your best month',
            },
            leadIn: { text: 'Follow me downstream.' },
            narration: [
                { text: 'People kept coming back to your product:\n61 thousand in the best month.' },
                { text: 'The river is that activity, month by\nmonth. It ran widest in August.' },
            ],
            chart: {
                kind: 'series',
                points: monthly(RIVER),
                highlight: { index: 7, label: 'Widest in August' },
            },
        },
        {
            type: 'flags',
            product: 'feature_flags',
            headline: {
                label: 'Feature flags',
                value: 7_200_000,
                format: 'compact',
                caption: 'flag evaluations this year',
            },
            leadIn: { text: 'Up ahead, the flags are flying.' },
            narration: [
                { text: '7 million flag evaluations this year.\nEvery flag here is a careful rollout.' },
                { text: 'Ship it to a few, watch closely,\nthen raise it for everyone.' },
            ],
            chart: { kind: 'ambient', intensity: 1 },
        },
        {
            type: 'dunes',
            product: 'channels',
            headline: {
                label: 'Where they came from',
                value: 32,
                format: 'percent',
                caption: 'came straight to you',
            },
            leadIn: { text: 'Now, across the dunes.' },
            narration: [
                { text: 'Where do visitors come from? Each dune\nis a channel, deeper for more people.' },
                { text: 'More than three in ten simply typed\nyour name. They already know you.' },
            ],
            chart: {
                kind: 'shares',
                items: [
                    { label: 'Direct', share: 32 },
                    { label: 'Organic search', share: 15 },
                    { label: 'Referral', share: 6 },
                    { label: 'Everything else', share: 47 },
                ],
            },
        },
        {
            type: 'storm',
            product: 'error_tracking',
            headline: {
                label: 'Error tracking',
                value: 4_689_000,
                format: 'compact',
                caption: 'exceptions caught this year',
            },
            leadIn: { text: 'Hmm. Clouds are gathering.' },
            narration: [
                { text: 'Storms happen. Error tracking caught\n4.7 million exceptions this year.' },
                { text: 'Every flash is a bug you saw\nbefore your customers told you.' },
            ],
            chart: { kind: 'ambient', intensity: 1 },
        },
        {
            type: 'tide',
            product: 'new_people',
            headline: {
                label: 'New people',
                value: sum(TIDE),
                format: 'compact',
                caption: 'new people, January to November',
            },
            leadIn: { text: 'Come along, down to the sea.' },
            narration: [
                { text: 'New people kept arriving, and\nthe tide rose month after month.' },
                { text: 'From 10 thousand in January\nto 23 thousand in November.' },
            ],
            chart: { kind: 'series', points: monthly(TIDE) },
        },
        {
            type: 'fireflies',
            product: 'session_replay',
            headline: {
                label: 'Session replay',
                value: sum(FIREFLIES),
                format: 'compact',
                caption: 'sessions recorded this year',
            },
            leadIn: { text: 'Night is falling. Look closer.' },
            narration: [
                { text: 'Every light is a session someone\ncould replay to see what happened.' },
                { text: '84 thousand recordings in November,\nup from 18 thousand in January.' },
            ],
            chart: { kind: 'series', points: monthly(FIREFLIES) },
        },
        {
            type: 'aurora',
            product: 'llm_analytics',
            headline: {
                label: 'LLM analytics',
                value: sum(AURORA),
                format: 'compact',
                caption: 'AI generations traced this year',
            },
            leadIn: { text: 'Further north, the sky lights up.' },
            narration: [
                { text: 'These are your AI calls: 2.7 million\ngenerations traced this year.' },
                { text: 'LLM analytics shows what each one\ncost and how it went.' },
            ],
            chart: { kind: 'series', points: monthly(AURORA) },
        },
        {
            type: 'constellation',
            product: 'mcp_analytics',
            headline: {
                label: 'MCP analytics',
                value: sum(CONSTELLATION),
                format: 'compact',
                caption: 'tool calls from agents since June',
            },
            leadIn: { text: 'One more thing, up in the stars.' },
            narration: [
                { text: 'Your newest constellation is MCP:\n2.6 million tool calls since June.' },
                { text: 'Agents kept busy, and only about\ntwo in a hundred calls failed.' },
            ],
            chart: { kind: 'series', points: monthly(CONSTELLATION, 5) },
        },
    ],
}
