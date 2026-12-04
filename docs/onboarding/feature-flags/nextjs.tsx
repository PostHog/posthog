import { OnboardingComponentsContext, createInstallation } from 'scenes/onboarding/shared/OnboardingDocsContentWrapper'

import { getNextJSInstallSteps } from '../product-analytics/nextjs'
import { StepDefinition } from '../steps'

export const getNextJSSteps = (ctx: OnboardingComponentsContext): StepDefinition[] => {
    const { CodeBlock, Markdown, Tab, dedent } = ctx

    // Get installation steps from product-analytics
    const installationSteps = getNextJSInstallSteps(ctx)

    // Add flag implementation steps
    const flagSteps: StepDefinition[] = [
        {
            title: 'Client-side rendering',
            badge: 'required' as const,
            content: (
                <>
                    <Markdown>
                        Use `useFeatureFlag` from `@posthog/next` in client components to read boolean flags, variants,
                        and payloads:
                    </Markdown>
                    <Markdown>**Basic flag implementation**</Markdown>
                    <CodeBlock
                        blocks={[
                            {
                                language: 'typescript',
                                file: 'app/components/MyFeature.tsx',
                                code: dedent`
                                    'use client'

                                    import { useFeatureFlag } from '@posthog/next'

                                    export function MyFeature() {
                                        const flag = useFeatureFlag('flag-key')
                                        return flag?.enabled ? <NewFeature /> : <OldFeature />
                                    }
                                `,
                            },
                        ]}
                    />
                    <Markdown>**Multivariate flags**</Markdown>
                    <CodeBlock
                        blocks={[
                            {
                                language: 'typescript',
                                file: 'app/components/MyVariantFeature.tsx',
                                code: dedent`
                                    'use client'

                                    import { useFeatureFlag } from '@posthog/next'

                                    export function MyVariantFeature() {
                                        const flag = useFeatureFlag('flag-key')

                                        if (flag?.variant === 'variant-key') {
                                            return <VariantFeature payload={flag.payload} />
                                        }

                                        return <DefaultFeature />
                                    }
                                `,
                            },
                        ]}
                    />
                </>
            ),
        },
        {
            title: 'Server-side rendering',
            badge: 'optional' as const,
            content: (
                <>
                    <Markdown>
                        Use `getPostHog()` from the `lib/posthog.ts` module created in the server-side setup step above
                        to evaluate feature flags on the server. It reads the request's identity automatically (or uses
                        your configured `getDistinctId` resolver):
                    </Markdown>
                    <Tab.Group tabs={['App router', 'Pages router']}>
                        <Tab.List>
                            <Tab>App router</Tab>
                            <Tab>Pages router</Tab>
                        </Tab.List>
                        <Tab.Panels>
                            <Tab.Panel>
                                <Markdown>**Basic flag implementation**</Markdown>
                                <CodeBlock
                                    blocks={[
                                        {
                                            language: 'typescript',
                                            file: 'app/api/example/route.ts',
                                            code: dedent`
                                                import { getPostHog } from '@/lib/posthog'

                                                export async function GET() {
                                                    const posthog = await getPostHog()
                                                    const flags = await posthog.evaluateFlags({ flagKeys: ['flag-key'] })

                                                    return Response.json({ enabled: flags.isEnabled('flag-key') })
                                                }
                                            `,
                                        },
                                    ]}
                                />
                                <Markdown>**Multivariate flags**</Markdown>
                                <CodeBlock
                                    blocks={[
                                        {
                                            language: 'typescript',
                                            file: 'app/api/variant/route.ts',
                                            code: dedent`
                                                import { getPostHog } from '@/lib/posthog'

                                                export async function GET() {
                                                    const posthog = await getPostHog()
                                                    const flags = await posthog.evaluateFlags({ flagKeys: ['flag-key'] })
                                                    const variant = flags.getFlag('flag-key')
                                                    const payload = flags.getFlagPayload('flag-key')

                                                    return Response.json({ variant, payload })
                                                }
                                            `,
                                        },
                                    ]}
                                />
                            </Tab.Panel>
                            <Tab.Panel>
                                <Markdown>
                                    Pass `ctx` to `getPostHog(ctx)` in `getServerSideProps`, or `getPostHog(req, res)`
                                    in Pages router API routes (`pages/api/*.ts`).
                                </Markdown>
                                <Markdown>**Basic flag implementation**</Markdown>
                                <CodeBlock
                                    blocks={[
                                        {
                                            language: 'typescript',
                                            file: 'pages/dashboard.tsx',
                                            code: dedent`
                                                import type { GetServerSideProps } from 'next'
                                                import { getPostHog } from '@/lib/posthog'

                                                export const getServerSideProps: GetServerSideProps = async (ctx) => {
                                                    const posthog = await getPostHog(ctx)
                                                    const flags = await posthog.evaluateFlags({ flagKeys: ['flag-key'] })

                                                    return {
                                                        props: {
                                                            enabled: flags.isEnabled('flag-key'),
                                                        },
                                                    }
                                                }
                                            `,
                                        },
                                    ]}
                                />
                                <Markdown>**Multivariate flags**</Markdown>
                                <CodeBlock
                                    blocks={[
                                        {
                                            language: 'typescript',
                                            file: 'pages/variant.tsx',
                                            code: dedent`
                                                import type { GetServerSideProps } from 'next'
                                                import { getPostHog } from '@/lib/posthog'

                                                export const getServerSideProps: GetServerSideProps = async (ctx) => {
                                                    const posthog = await getPostHog(ctx)
                                                    const flags = await posthog.evaluateFlags({ flagKeys: ['flag-key'] })
                                                    const variant = flags.getFlag('flag-key') ?? null
                                                    const payload = flags.getFlagPayload('flag-key') ?? null

                                                    return {
                                                        props: {
                                                            variant,
                                                            payload,
                                                        },
                                                    }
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
            title: 'Running experiments',
            badge: 'optional' as const,
            content: (
                <Markdown>
                    Experiments run on top of our feature flags. Once you've implemented the flag in your code, you run
                    an experiment by creating a new experiment in the PostHog dashboard.
                </Markdown>
            ),
        },
    ]

    return [...installationSteps, ...flagSteps]
}

export const NextJSInstallation = createInstallation(getNextJSSteps)
