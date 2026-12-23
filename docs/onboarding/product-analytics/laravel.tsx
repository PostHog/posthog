import {
    OnboardingComponentsContext,
    createInstallation,
} from 'scenes/settings/environment/OnboardingDocsContentWrapper'

import { StepDefinition } from '../steps'

export const getLaravelInstallSteps = (ctx: OnboardingComponentsContext): StepDefinition[] => {
    const { CodeBlock, Markdown, dedent } = ctx

    return [
        {
            title: 'Install the package',
            badge: 'required',
            content: (
                <>
                    <Markdown>Install the PostHog Laravel library using Composer:</Markdown>
                    <CodeBlock
                        blocks={[
                            {
                                language: 'bash',
                                file: 'Terminal',
                                code: dedent`
                                composer require posthog/posthog-laravel
                                php artisan posthog:install
                            `,
                            },
                        ]}
                    />
                </>
            ),
        },
        {
            title: 'Configure PostHog',
            badge: 'required',
            content: (
                <>
                    <Markdown>Configure PostHog in your server environment:</Markdown>
                    <CodeBlock
                        blocks={[
                            {
                                language: 'bash',
                                file: '.env',
                                code: dedent`
                                POSTHOG_PROJECT_TOKEN=<ph_project_token>
                                POSTHOG_HOST=<ph_client_api_host>
                                POSTHOG_ENABLED=true
                            `,
                            },
                        ]}
                    />
                </>
            ),
        },
    ]
}

export const getLaravelEventStep = (ctx: OnboardingComponentsContext): StepDefinition => {
    const { CodeBlock, Markdown, dedent } = ctx

    return {
        title: 'Send events',
        badge: 'optional',
        content: (
            <>
                <Markdown>Capture custom events using the PostHog client:</Markdown>
                <CodeBlock
                    blocks={[
                        {
                            language: 'php',
                            file: 'PHP',
                            code: dedent`
                                use PostHog\\Laravel\\Facades\\PostHog;

                                PostHog::capture('test-event', [], 'test-user');
                            `,
                        },
                    ]}
                />
            </>
        ),
    }
}

export const getLaravelSteps = (ctx: OnboardingComponentsContext): StepDefinition[] => [
    ...getLaravelInstallSteps(ctx),
    getLaravelEventStep(ctx),
]

export const LaravelInstallation = createInstallation(getLaravelSteps)
