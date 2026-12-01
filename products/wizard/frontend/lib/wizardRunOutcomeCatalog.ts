import type { WizardRunApi } from '../generated/api.schemas'

export interface WizardRunOutcomeDetails {
    title: string
    description: string
    resolution: string
}

const NOTHING_TO_SET_UP_BY_REASON: Record<string, Omit<WizardRunOutcomeDetails, 'title'>> = {
    'no-projects': {
        description: 'The setup agent found no app in this repository.',
        resolution: 'Select the repository that contains your app, then run the program again.',
    },
    'unsupported-framework': {
        description: 'The setup agent found projects, but none of them uses a framework this program supports.',
        resolution: 'Follow the manual setup guide for your framework.',
    },
    'has-posthog': {
        description: 'PostHog is already set up in every app the setup agent found.',
        resolution: 'No action is needed. To add more to this project, choose another program in the Wizard Library.',
    },
    library: {
        description: 'This repository holds only libraries, and this program sets up apps.',
        resolution: 'Select the repository that contains your app, then run the program again.',
    },
    tooling: {
        description: 'This repository holds only build or configuration tooling, and this program sets up apps.',
        resolution: 'Select the repository that contains your app, then run the program again.',
    },
    'workspace-root': {
        description: 'The setup agent found only a workspace root, with no app inside it.',
        resolution: 'Select the repository that contains your app, then run the program again.',
    },
    'not-applicable': {
        description: 'This program does not apply to any project the setup agent found.',
        resolution: 'Choose a program that fits this project in the Wizard Library.',
    },
    'unsupported-platform': {
        description: 'The setup agent found projects, but this program does not support their platform yet.',
        resolution: 'Follow the manual setup guide for your platform.',
    },
    'needs-posthog': {
        description: 'This program builds on PostHog, and PostHog is not installed in this repository yet.',
        resolution: 'Run the PostHog integration program first, then run this program again.',
    },
    'needs-stripe': {
        description: 'This program needs the Stripe SDK, and the setup agent found none in this repository.',
        resolution: 'Add Stripe to your app, then run the program again.',
    },
    'no-sdks': {
        description: 'The setup agent found no SDK in this repository that this program works with.',
        resolution: 'Install an SDK that this program supports, then run the program again.',
    },
    'no-web-frontend': {
        description: 'This program needs a web frontend, and the setup agent found none in this repository.',
        resolution: 'Select the repository that contains your web app, then run the program again.',
    },
    'no-llm-calls': {
        description: 'This program needs code that calls an LLM, and the setup agent found none in this repository.',
        resolution: 'Select the repository that calls an LLM, then run the program again.',
    },
    'no-mcp-server': {
        description: 'This program needs an MCP server, and the setup agent found none in this repository.',
        resolution: 'Select the repository that contains your MCP server, then run the program again.',
    },
    'no-email-provider': {
        description: 'This program needs an email provider, and the setup agent found none in this repository.',
        resolution: 'Add an email provider to your app, then run the program again.',
    },
    'no-analytics-sdk': {
        description: 'The setup agent found no Amplitude, Mixpanel, Segment or Statsig SDK to migrate from.',
        resolution: 'No migration is needed. To set up PostHog here, run the PostHog integration program.',
    },
}

const NOTHING_TO_SET_UP_FALLBACK: Omit<WizardRunOutcomeDetails, 'title'> = {
    description: 'The setup agent found nothing in this repository that this program can set up.',
    resolution: 'Choose a program that fits this project, or select another repository.',
}

export function wizardRunOutcomeDetails(
    run: Pick<WizardRunApi, 'outcome' | 'outcome_reason'>
): WizardRunOutcomeDetails | null {
    if (run.outcome !== 'nothing_to_set_up') {
        return null
    }
    return {
        title: 'Nothing to set up',
        ...((run.outcome_reason && NOTHING_TO_SET_UP_BY_REASON[run.outcome_reason]) || NOTHING_TO_SET_UP_FALLBACK),
    }
}
