import { OnboardingComponentsContext, createInstallation } from 'scenes/onboarding/shared/OnboardingDocsContentWrapper'

import { StepDefinition } from '../steps'
import { SDK_DEFAULTS_DATE } from './_snippets/sdkDefaults'

export const getNextJSSetupSteps = (ctx: OnboardingComponentsContext): StepDefinition[] => {
    const { CodeBlock, Markdown, CalloutBox, Tab, dedent } = ctx

    return [
        {
            title: 'Install the package',
            badge: 'required',
            content: (
                <>
                    <Markdown>Install `@posthog/next` using your package manager:</Markdown>
                    <CodeBlock
                        blocks={[
                            {
                                language: 'bash',
                                file: 'npm',
                                code: dedent`
                                    npm install @posthog/next@1
                                `,
                            },
                            {
                                language: 'bash',
                                file: 'yarn',
                                code: dedent`
                                    yarn add @posthog/next@1
                                `,
                            },
                            {
                                language: 'bash',
                                file: 'pnpm',
                                code: dedent`
                                    pnpm add @posthog/next@1
                                `,
                            },
                            {
                                language: 'bash',
                                file: 'bun',
                                code: dedent`
                                    bun add @posthog/next@1
                                `,
                            },
                        ]}
                    />
                </>
            ),
        },
        {
            title: 'Add environment variables',
            badge: 'required',
            content: (
                <>
                    <Markdown>
                        Add your PostHog project token and host to your `.env.local` file and to your hosting provider
                        (e.g., Vercel, Netlify). These values need to start with `NEXT_PUBLIC_` to be accessible on the
                        client-side.
                    </Markdown>
                    <CodeBlock
                        blocks={[
                            {
                                language: 'bash',
                                file: '.env.local',
                                code: dedent`
                                    NEXT_PUBLIC_POSTHOG_PROJECT_TOKEN=<ph_project_token>
                                    NEXT_PUBLIC_POSTHOG_HOST=<ph_client_api_host>
                                `,
                            },
                        ]}
                    />
                </>
            ),
        },
        {
            title: 'Wrap your app with PostHogProvider',
            badge: 'required',
            content: (
                <>
                    <Markdown>Choose the integration method based on your router type.</Markdown>

                    <Tab.Group tabs={['App router', 'Pages router']}>
                        <Tab.List>
                            <Tab>App router</Tab>
                            <Tab>Pages router</Tab>
                        </Tab.List>
                        <Tab.Panels>
                            <Tab.Panel>
                                <Markdown>
                                    Add `PostHogProvider` and `PostHogPageView` to your `app/layout.tsx`:
                                </Markdown>
                                <CodeBlock
                                    blocks={[
                                        {
                                            language: 'typescript',
                                            file: 'app/layout.tsx',
                                            code: dedent`
                                                import './globals.css'
                                                import { PostHogProvider, PostHogPageView } from '@posthog/next'

                                                export default function RootLayout({ children }: { children: React.ReactNode }) {
                                                    return (
                                                        <html lang="en">
                                                            <body>
                                                                <PostHogProvider
                                                                    clientOptions={{
                                                                        defaults: '${SDK_DEFAULTS_DATE}',
                                                                    }}
                                                                >
                                                                    <PostHogPageView />
                                                                    {children}
                                                                </PostHogProvider>
                                                            </body>
                                                        </html>
                                                    )
                                                }
                                            `,
                                        },
                                    ]}
                                />
                            </Tab.Panel>
                            <Tab.Panel>
                                <Markdown>
                                    For the Pages router, import from `@posthog/next/pages` in `pages/_app.tsx`:
                                </Markdown>
                                <CodeBlock
                                    blocks={[
                                        {
                                            language: 'typescript',
                                            file: 'pages/_app.tsx',
                                            code: dedent`
                                                import type { AppProps } from 'next/app'
                                                import { PostHogProvider, PostHogPageView } from '@posthog/next/pages'

                                                export default function App({ Component, pageProps }: AppProps) {
                                                    return (
                                                        <PostHogProvider
                                                            projectToken={process.env.NEXT_PUBLIC_POSTHOG_PROJECT_TOKEN!}
                                                            clientOptions={{
                                                                api_host: process.env.NEXT_PUBLIC_POSTHOG_HOST,
                                                                defaults: '${SDK_DEFAULTS_DATE}',
                                                            }}
                                                        >
                                                            <PostHogPageView />
                                                            <Component {...pageProps} />
                                                        </PostHogProvider>
                                                    )
                                                }
                                            `,
                                        },
                                    ]}
                                />
                            </Tab.Panel>
                        </Tab.Panels>
                    </Tab.Group>

                    <CalloutBox type="fyi" title="Defaults option">
                        <Markdown>
                            The `defaults` option automatically configures PostHog with recommended settings for new
                            projects. See [SDK defaults](https://posthog.com/docs/libraries/js#sdk-defaults) for
                            details.
                        </Markdown>
                    </CalloutBox>
                </>
            ),
        },
        {
            title: 'Add the proxy file',
            badge: 'recommended',
            content: (
                <>
                    <Markdown>
                        Create `proxy.ts` in your project root (`middleware.ts` on Next.js 15 and earlier) to keep
                        client and server identity in sync and proxy PostHog requests through `/ingest`:
                    </Markdown>
                    <CodeBlock
                        blocks={[
                            {
                                language: 'typescript',
                                file: 'proxy.ts',
                                code: dedent`
                                    import { postHogMiddleware } from '@posthog/next'

                                    export default postHogMiddleware({ proxy: true })

                                    export const config = {
                                        matcher: ['/((?!_next/static|_next/image|favicon.ico).*)'],
                                    }
                                `,
                            },
                        ]}
                    />
                    <Markdown>
                        Add `skipTrailingSlashRedirect: true` to `next.config.ts` so Next.js doesn't redirect PostHog
                        API requests before the proxy forwards them:
                    </Markdown>
                    <CodeBlock
                        blocks={[
                            {
                                language: 'typescript',
                                file: 'next.config.ts',
                                code: dedent`
                                    import type { NextConfig } from 'next'

                                    const nextConfig: NextConfig = {
                                        skipTrailingSlashRedirect: true,
                                    }

                                    export default nextConfig
                                `,
                            },
                        ]}
                    />
                    <Markdown>
                        Then set `api_host: '/ingest'` in `PostHogProvider`'s `clientOptions` so browser requests go
                        through your proxy (`PostHogProvider` derives `ui_host` automatically from
                        `NEXT_PUBLIC_POSTHOG_HOST`):
                    </Markdown>
                    <CodeBlock
                        blocks={[
                            {
                                language: 'typescript',
                                file: 'PostHogProvider',
                                code: dedent`
                                    <PostHogProvider
                                        clientOptions={{
                                            api_host: '/ingest',
                                            defaults: '${SDK_DEFAULTS_DATE}',
                                        }}
                                    >
                                `,
                            },
                        ]}
                    />
                </>
            ),
        },
    ]
}

export const getNextJSClientAccessStep = (ctx: OnboardingComponentsContext): StepDefinition => {
    const { CodeBlock, Markdown, dedent } = ctx

    return {
        title: 'Accessing PostHog on the client',
        badge: 'recommended',
        content: (
            <>
                <Markdown>Use the `usePostHog` hook from `@posthog/next` in client components:</Markdown>
                <CodeBlock
                    blocks={[
                        {
                            language: 'typescript',
                            file: 'app/checkout/page.tsx',
                            code: dedent`
                                'use client'

                                import { usePostHog } from '@posthog/next'

                                export default function CheckoutPage() {
                                    const posthog = usePostHog()

                                    function handlePurchase() {
                                        posthog.capture('purchase_completed', { amount: 99 })
                                    }

                                    return <button onClick={handlePurchase}>Complete purchase</button>
                                }
                            `,
                        },
                    ]}
                />
            </>
        ),
    }
}

export const getNextJSClientSteps = (ctx: OnboardingComponentsContext): StepDefinition[] => [
    ...getNextJSSetupSteps(ctx),
    getNextJSClientAccessStep(ctx),
]

export const getNextJSServerSteps = (ctx: OnboardingComponentsContext): StepDefinition[] => {
    const { CodeBlock, Markdown, CalloutBox, Tab, dedent } = ctx

    return [
        {
            title: 'Server-side setup',
            badge: 'optional',
            content: (
                <>
                    <Markdown>
                        Use `createPostHog()` from `@posthog/next` to capture events and evaluate feature flags on the
                        server without manual client lifecycle management. Choose the method based on your router type:
                    </Markdown>

                    <Tab.Group tabs={['App router', 'Pages router']}>
                        <Tab.List>
                            <Tab>App router</Tab>
                            <Tab>Pages router</Tab>
                        </Tab.List>
                        <Tab.Panels>
                            <Tab.Panel>
                                <Markdown>
                                    Create a shared server module in `lib/posthog.ts` and call `getPostHog()` in Route
                                    Handlers, Server Actions, or Server Components:
                                </Markdown>
                                <CodeBlock
                                    blocks={[
                                        {
                                            language: 'typescript',
                                            file: 'lib/posthog.ts',
                                            code: dedent`
                                                import { createPostHog } from '@posthog/next'

                                                export const { getPostHog } = createPostHog()
                                            `,
                                        },
                                    ]}
                                />
                                <CodeBlock
                                    blocks={[
                                        {
                                            language: 'typescript',
                                            file: 'app/api/example/route.ts',
                                            code: dedent`
                                                import { getPostHog } from '@/lib/posthog'

                                                export async function POST() {
                                                    const posthog = await getPostHog()

                                                    posthog.capture({
                                                        event: 'event_name',
                                                    })

                                                    return Response.json({ success: true })
                                                }
                                            `,
                                        },
                                    ]}
                                />
                                <Markdown>You can also use `getPostHog()` in server actions:</Markdown>
                                <CodeBlock
                                    blocks={[
                                        {
                                            language: 'typescript',
                                            file: 'app/actions.ts',
                                            code: dedent`
                                                'use server'

                                                import { getPostHog } from '@/lib/posthog'

                                                export async function myServerAction() {
                                                    const posthog = await getPostHog()

                                                    posthog.capture({
                                                        event: 'server_action_completed',
                                                    })
                                                }
                                            `,
                                        },
                                    ]}
                                />
                            </Tab.Panel>
                            <Tab.Panel>
                                <Markdown>
                                    For the Pages router, import `createPostHog` from `@posthog/next/pages`, then call
                                    `getPostHog(ctx)` in `getServerSideProps` or `getPostHog(req, res)` in API routes:
                                </Markdown>
                                <CodeBlock
                                    blocks={[
                                        {
                                            language: 'typescript',
                                            file: 'lib/posthog.ts',
                                            code: dedent`
                                                import { createPostHog } from '@posthog/next/pages'

                                                export const { getPostHog } = createPostHog()
                                            `,
                                        },
                                    ]}
                                />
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

                                                    const flags = await posthog.evaluateFlags({ flagKeys: ['new-dashboard'] })
                                                    return {
                                                        props: {
                                                            showNewDashboard: flags.isEnabled('new-dashboard'),
                                                        },
                                                    }
                                                }
                                            `,
                                        },
                                    ]}
                                />
                                <Markdown>You can also use `getPostHog(req, res)` in Pages router API routes:</Markdown>
                                <CodeBlock
                                    blocks={[
                                        {
                                            language: 'typescript',
                                            file: 'pages/api/example.ts',
                                            code: dedent`
                                                import type { NextApiRequest, NextApiResponse } from 'next'
                                                import { getPostHog } from '@/lib/posthog'

                                                export default async function handler(req: NextApiRequest, res: NextApiResponse) {
                                                    const posthog = await getPostHog(req, res)

                                                    posthog.capture({
                                                        event: 'event_name',
                                                    })

                                                    res.status(200).json({ success: true })
                                                }
                                            `,
                                        },
                                    ]}
                                />
                            </Tab.Panel>
                        </Tab.Panels>
                    </Tab.Group>

                    <CalloutBox type="fyi" title="Automatic flushing and trusted identity">
                        <Markdown>
                            On Vercel, `@posthog/next` automatically detects `waitUntil` from `@vercel/functions` so
                            events flush without manual `shutdown()` calls. Pass a `getDistinctId` callback to
                            `createPostHog()` when you want server events and flags to use your authenticated session ID
                            by default.
                        </Markdown>
                    </CalloutBox>
                </>
            ),
        },
    ]
}

export const getNextJSInstallSteps = (ctx: OnboardingComponentsContext): StepDefinition[] => [
    ...getNextJSClientSteps(ctx),
    ...getNextJSServerSteps(ctx),
]

export const getNextJSEventStep = (
    ctx: OnboardingComponentsContext,
    options?: { includeServer?: boolean }
): StepDefinition => {
    const { Markdown, dedent } = ctx
    const includeServer = options?.includeServer ?? true

    return {
        title: 'Send events',
        badge: 'recommended',
        content: (
            <>
                <Markdown>
                    {dedent`
                        Click around and view a couple of pages to generate events. \`PostHogPageView\` and \`PostHogProvider\` automatically capture pageviews, clicks, and other interactions for you.

                        ${
                            includeServer
                                ? "To capture custom events, call `posthog.capture('my_custom_event', { property: 'value' })` with the client returned by `usePostHog()` in client components, or `posthog.capture({ event: 'my_custom_event' })` with `getPostHog()` on the server."
                                : "To capture custom events, call `posthog.capture('my_custom_event', { property: 'value' })` with the client returned by `usePostHog()` in client components."
                        }
                    `}
                </Markdown>
            </>
        ),
    }
}

export const getNextJSSteps = (ctx: OnboardingComponentsContext): StepDefinition[] => [
    ...getNextJSInstallSteps(ctx),
    getNextJSEventStep(ctx),
]

export const NextJSInstallation = createInstallation(getNextJSSteps)
