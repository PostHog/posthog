import { type FontFamilyDefinition, useFonts } from 'expo-font'

import { roundHogFamily } from './fontFamily'

const faces: FontFamilyDefinition[] = [
    {
        fontFamily: roundHogFamily,
        fontDefinitions: [
            { path: require('../../node_modules/.cache/posthog/roundhog/RoundHog.ttf'), weight: 400, style: 'normal' },
            {
                path: require('../../node_modules/.cache/posthog/roundhog/RoundHog-Italic.ttf'),
                weight: 400,
                style: 'italic',
            },
            {
                path: require('../../node_modules/.cache/posthog/roundhog/RoundHog-Medium.ttf'),
                weight: 500,
                style: 'normal',
            },
            {
                path: require('../../node_modules/.cache/posthog/roundhog/RoundHog-Medium-Italic.ttf'),
                weight: 500,
                style: 'italic',
            },
            {
                path: require('../../node_modules/.cache/posthog/roundhog/RoundHog-SemiBold.ttf'),
                weight: 600,
                style: 'normal',
            },
            {
                path: require('../../node_modules/.cache/posthog/roundhog/RoundHog-SemiBold-Italic.ttf'),
                weight: 600,
                style: 'italic',
            },
            {
                path: require('../../node_modules/.cache/posthog/roundhog/RoundHog-Bold.ttf'),
                weight: 700,
                style: 'normal',
            },
            {
                path: require('../../node_modules/.cache/posthog/roundhog/RoundHog-Bold-Italic.ttf'),
                weight: 700,
                style: 'italic',
            },
        ],
    },
]

export function useRoundHogFonts(): ReturnType<typeof useFonts> {
    return useFonts(faces)
}
