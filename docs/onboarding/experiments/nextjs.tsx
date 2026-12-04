import { OnboardingComponentsContext, createInstallation } from 'scenes/onboarding/shared/OnboardingDocsContentWrapper'

import { getNextJSSetupSteps } from '../product-analytics/nextjs'
import { StepDefinition } from '../steps'

export const getNextJSSteps = (ctx: OnboardingComponentsContext): StepDefinition[] => {
    const { CodeBlock, Markdown, Tab, dedent } = ctx

    // Add experiments-specific steps
    const experimentSteps: StepDefinition[] = [
        {
            title: 'Implement your experiment',
            badge: 'required',
            content: (
                <>
                    <Markdown>
                        {dedent`
                            Experiments run on top of our feature flags. You can define which version of your code runs based on the return value of the feature flag:
                        `}
                    </Markdown>

                    <Tab.Group tabs={['Client-side', 'Server-side']}>
                        <Tab.List>
                            <Tab>Client-side</Tab>
                            <Tab>Server-side</Tab>
                        </Tab.List>
                        <Tab.Panels>
                            <Tab.Panel>
                                <Markdown>
                                    {dedent`
                                        For client-side experiments in React components, use the \`useFeatureFlag\` hook or the \`PostHogFeature\` component from \`@posthog/next\`:
                                    `}
                                </Markdown>
                                <CodeBlock
                                    blocks={[
                                        {
                                            language: 'typescript',
                                            file: 'app/components/MyExperiment.tsx',
                                            code: dedent`
                                                'use client'

                                                import { useFeatureFlag, PostHogFeature } from '@posthog/next'

                                                export function MyExperiment() {
                                                    const flag = useFeatureFlag('experiment-flag-key')

                                                    if (flag?.variant === 'test') {
                                                        return <TestVariant />
                                                    }

                                                    return <ControlVariant />
                                                }

                                                // Or declaratively with PostHogFeature:
                                                export function MyDeclarativeExperiment() {
                                                    return (
                                                        <PostHogFeature
                                                            flag="experiment-flag-key"
                                                            match="test"
                                                            fallback={<ControlVariant />}
                                                        >
                                                            <TestVariant />
                                                        </PostHogFeature>
                                                    )
                                                }
                                            `,
                                        },
                                    ]}
                                />
                            </Tab.Panel>
                            <Tab.Panel>
                                <Markdown>
                                    {dedent`
                                        For server-side experiments, create a shared server helper in \`lib/posthog.ts\` with \`createPostHog()\` from \`@posthog/next\` (App router) or \`@posthog/next/pages\` (Pages router):
                                    `}
                                </Markdown>
                                <CodeBlock
                                    blocks={[
                                        {
                                            language: 'typescript',
                                            file: 'App router (lib/posthog.ts)',
                                            code: dedent`
                                                import { createPostHog } from '@posthog/next'

                                                export const { getPostHog } = createPostHog()
                                            `,
                                        },
                                        {
                                            language: 'typescript',
                                            file: 'Pages router (lib/posthog.ts)',
                                            code: dedent`
                                                import { createPostHog } from '@posthog/next/pages'

                                                export const { getPostHog } = createPostHog()
                                            `,
                                        },
                                    ]}
                                />
                                <Markdown>
                                    {dedent`
                                        Then call \`evaluateFlags()\` on the request-scoped client. In the Pages router, pass \`ctx\` to \`getPostHog(ctx)\` inside \`getServerSideProps\` (or \`getPostHog(req, res)\` in API routes):
                                    `}
                                </Markdown>
                                <CodeBlock
                                    blocks={[
                                        {
                                            language: 'typescript',
                                            file: 'App router (app/page.tsx)',
                                            code: dedent`
                                                import { getPostHog } from '@/lib/posthog'

                                                export default async function Page() {
                                                    const posthog = await getPostHog()
                                                    const flags = await posthog.evaluateFlags({
                                                        flagKeys: ['experiment-flag-key'],
                                                    })
                                                    const variant = flags.getFlag('experiment-flag-key')

                                                    if (variant === 'test') {
                                                        return <TestVariant />
                                                    }

                                                    return <ControlVariant />
                                                }
                                            `,
                                        },
                                        {
                                            language: 'typescript',
                                            file: 'Pages router (pages/index.tsx)',
                                            code: dedent`
                                                import type { GetServerSideProps } from 'next'
                                                import { getPostHog } from '@/lib/posthog'

                                                export const getServerSideProps: GetServerSideProps = async (ctx) => {
                                                    const posthog = await getPostHog(ctx)
                                                    const flags = await posthog.evaluateFlags({
                                                        flagKeys: ['experiment-flag-key'],
                                                    })
                                                    const variant = flags.getFlag('experiment-flag-key') ?? null

                                                    return { props: { variant } }
                                                }

                                                export default function Page({ variant }: { variant: string | boolean | null }) {
                                                    if (variant === 'test') {
                                                        return <TestVariant />
                                                    }

                                                    return <ControlVariant />
                                                }
                                            `,
                                        },
                                    ]}
                                />
                            </Tab.Panel>
                        </Tab.Panels>
                    </Tab.Group>
                </>
            ),
        },
        {
            title: 'Run your experiment',
            badge: 'required',
            content: (
                <Markdown>
                    {dedent`
                        Once you've implemented the feature flag in your code, you'll enable it for a target audience by creating a new experiment in the PostHog dashboard.
                    `}
                </Markdown>
            ),
        },
    ]

    return [...getNextJSSetupSteps(ctx), ...experimentSteps]
}

export const NextJSInstallation = createInstallation(getNextJSSteps)
