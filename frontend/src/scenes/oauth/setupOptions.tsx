import { IconGithub, IconGlobe, IconTerminal } from '@posthog/icons'

// pinned: values of the `option` property on the setup step's and the setup tab's option events
export type SetupOptionKey = 'hog_setup' | 'github' | 'no_codebase'

export type SetupOption = {
    key: SetupOptionKey
    icon: JSX.Element
    title: string
    description: string
    heading: string
    intro: string
}

export const SETUP_OPTIONS: SetupOption[] = [
    {
        key: 'hog_setup',
        icon: <IconTerminal />,
        title: 'Set up with your coding agent',
        description: 'Copy a prompt to paste into the coding agent you use in your project.',
        heading: 'Set up with your coding agent',
        intro: "Paste this prompt into your coding agent, in your app's folder. The agent runs the PostHog command line tool, which adds PostHog to your code and checks that events arrive.",
    },
    {
        key: 'github',
        icon: <IconGithub />,
        title: 'Open a pull request',
        description: 'Connect GitHub and pick a repository. The setup agent opens a pull request that adds PostHog.',
        heading: 'Open a pull request',
        intro: 'The setup agent runs in the cloud and opens a pull request that adds PostHog to your code. Review and merge it when you are ready.',
    },
    {
        key: 'no_codebase',
        icon: <IconGlobe />,
        title: "I don't have a codebase",
        description: 'Add PostHog to a site built with Webflow, WordPress, Framer, or another website builder.',
        heading: 'Add PostHog to your website builder',
        intro: 'PostHog has guides for Webflow, WordPress, Framer, Shopify, Bubble, and other website builders. Follow the guide for yours to add PostHog to your site.',
    },
]

export const SITE_BUILDER_DOCS_URL = 'https://posthog.com/docs/services'
