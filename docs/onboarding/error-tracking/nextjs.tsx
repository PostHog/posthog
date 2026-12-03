import { OnboardingComponentsContext, createInstallation } from 'scenes/onboarding/shared/OnboardingDocsContentWrapper'

import { SDK_DEFAULTS_DATE } from '../product-analytics/_snippets/sdkDefaults'
import { getNextJSClientSteps } from '../product-analytics/nextjs'
import { StepDefinition } from '../steps'

export const getNextJSSteps = (ctx: OnboardingComponentsContext): StepDefinition[] => {
    const { CodeBlock, Markdown, Tab, dedent } = ctx

    const clientSteps = getNextJSClientSteps(ctx)

    const captureClientExceptionsStep: StepDefinition = {
        title: 'Capture client-side exceptions',
        badge: 'required',
        content: (
            <>
                <Markdown>
                    {dedent`
                        \`@posthog/next\` enables automatic browser exception capture by default (\`capture_exceptions: true\`). You can disable it anytime with \`clientOptions={{ capture_exceptions: false }}\` on \`PostHogProvider\`.

                        You can also manually capture exceptions using \`posthog.captureException(error, additionalProperties)\`, especially inside error boundaries, which catch errors before autocapture sees them:
                    `}
                </Markdown>
                <Tab.Group tabs={['App router', 'Pages router']}>
                    <Tab.List>
                        <Tab>App router</Tab>
                        <Tab>Pages router</Tab>
                    </Tab.List>
                    <Tab.Panels>
                        <Tab.Panel>
                            <Markdown>
                                {dedent`
                                    Next.js uses [error boundaries](https://nextjs.org/docs/app/building-your-application/routing/error-handling#using-error-boundaries) to handle uncaught exceptions by rendering a fallback UI instead of the crashing components. To set one up, create an \`error.tsx\` file in any of your route directories and capture the error in \`useEffect\`. An error boundary catches the error before autocapture sees it, so add the capture to **every** \`error.tsx\` your app has:
                                `}
                            </Markdown>
                            <CodeBlock
                                blocks={[
                                    {
                                        language: 'typescript',
                                        file: 'error.tsx',
                                        code: dedent`
                                            'use client'
                                            import { usePostHog } from '@posthog/next'
                                            import { useEffect } from 'react'

                                            export default function Error({
                                              error,
                                              reset,
                                            }: {
                                              error: Error & { digest?: string }
                                              reset: () => void
                                            }) {
                                              const posthog = usePostHog()

                                              useEffect(() => {
                                                posthog.captureException(error)
                                              }, [error, posthog])
                                              return (
                                                ...
                                              )
                                            }
                                        `,
                                    },
                                ]}
                            />
                            <Markdown>
                                {dedent`
                                    Also add the capture to a [Global Error component](https://nextjs.org/docs/app/building-your-application/routing/error-handling#handling-global-errors) at \`app/global-error.tsx\`, and create one if your app has none: it catches errors in the root layout before \`PostHogProvider\` mounts. Because \`PostHogProvider\` is not mounted when \`global-error.tsx\` renders, install \`posthog-js\` directly if you use strict dependency resolution (such as \`pnpm\`) and initialize it before capturing (use \`api_host: '/ingest'\` if you configured the reverse proxy):
                                `}
                            </Markdown>
                            <CodeBlock
                                blocks={[
                                    {
                                        language: 'typescript',
                                        file: 'app/global-error.tsx',
                                        code: dedent`
                                            'use client'
                                            import posthog from 'posthog-js'
                                            import NextError from 'next/error'
                                            import { useEffect } from 'react'

                                            export default function GlobalError({
                                              error,
                                              reset,
                                            }: {
                                              error: Error & { digest?: string }
                                              reset: () => void
                                            }) {
                                              useEffect(() => {
                                                if (!posthog.__loaded && process.env.NEXT_PUBLIC_POSTHOG_PROJECT_TOKEN) {
                                                  posthog.init(process.env.NEXT_PUBLIC_POSTHOG_PROJECT_TOKEN, {
                                                    api_host: process.env.NEXT_PUBLIC_POSTHOG_HOST,
                                                  })
                                                }
                                                posthog.captureException(error)
                                              }, [error])
                                              return (
                                                // global-error must include html and body tags
                                                <html>
                                                  <body>
                                                    {/* \`NextError\` is the default Next.js error page component */}
                                                    <NextError statusCode={0} />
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
                                {dedent`
                                    For Pages Router, you can use React's [Error Boundaries](https://react.dev/reference/react/Component#catching-rendering-errors-with-an-error-boundary) to catch JavaScript errors anywhere in the component tree. Create an error boundary that receives the client from \`usePostHog\` and reports errors in \`componentDidCatch\`:
                                `}
                            </Markdown>
                            <CodeBlock
                                blocks={[
                                    {
                                        language: 'typescript',
                                        file: 'components/ErrorBoundary.tsx',
                                        code: dedent`
                                            import React from 'react'
                                            import { usePostHog } from '@posthog/next'

                                            type PostHogClient = ReturnType<typeof usePostHog>

                                            interface ErrorBoundaryInnerProps {
                                              posthog: PostHogClient
                                              children: React.ReactNode
                                            }

                                            interface ErrorBoundaryState {
                                              hasError: boolean
                                            }

                                            class ErrorBoundaryInner extends React.Component<ErrorBoundaryInnerProps, ErrorBoundaryState> {
                                              state: ErrorBoundaryState = { hasError: false }

                                              static getDerivedStateFromError(): ErrorBoundaryState {
                                                return { hasError: true }
                                              }

                                              componentDidCatch(error: Error, errorInfo: React.ErrorInfo) {
                                                this.props.posthog.captureException(error, {
                                                  componentStack: errorInfo.componentStack,
                                                })
                                              }

                                              render() {
                                                if (this.state.hasError) {
                                                  return <h2>Something went wrong.</h2>
                                                }
                                                return this.props.children
                                              }
                                            }

                                            export default function ErrorBoundary({ children }: { children: React.ReactNode }) {
                                              const posthog = usePostHog()
                                              return <ErrorBoundaryInner posthog={posthog}>{children}</ErrorBoundaryInner>
                                            }
                                        `,
                                    },
                                ]}
                            />
                            <Markdown>
                                {dedent`
                                    Then wrap your app with \`ErrorBoundary\` inside \`PostHogProvider\` in \`pages/_app.tsx\`:
                                `}
                            </Markdown>
                            <CodeBlock
                                blocks={[
                                    {
                                        language: 'typescript',
                                        file: 'pages/_app.tsx',
                                        code: dedent`
                                            import type { AppProps } from 'next/app'
                                            import { PostHogProvider, PostHogPageView } from '@posthog/next/pages'
                                            import ErrorBoundary from '../components/ErrorBoundary'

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
                                                  <ErrorBoundary>
                                                    <Component {...pageProps} />
                                                  </ErrorBoundary>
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
            </>
        ),
    }

    const verifyClientStep: StepDefinition = {
        title: 'Verify error tracking',
        badge: 'recommended',
        checkpoint: true,
        content: (
            <Markdown>
                {dedent`
                    Check that exception events appear in the [activity feed](https://app.posthog.com/activity/events).
                `}
            </Markdown>
        ),
    }

    const installServerStep: StepDefinition = {
        title: 'Installing PostHog SDK for server-side',
        badge: 'required',
        content: (
            <>
                <Markdown>
                    {dedent`
                        Next.js enables you to both server-side render pages and add server-side functionality. \`@posthog/next\` handles server-side request errors via \`onRequestError\` and \`withPostHogProxy\`. To also capture uncaught process exceptions and unhandled promise rejections outside a request, install \`posthog-node\` v6:
                    `}
                </Markdown>
                <CodeBlock
                    blocks={[
                        { language: 'bash', file: 'npm', code: dedent`npm install posthog-node@6` },
                        { language: 'bash', file: 'yarn', code: dedent`yarn add posthog-node@6` },
                        { language: 'bash', file: 'pnpm', code: dedent`pnpm add posthog-node@6` },
                        { language: 'bash', file: 'bun', code: dedent`bun add posthog-node@6` },
                    ]}
                />
                <Markdown>
                    {dedent`
                        Then create a \`lib/posthog-server.js\` file that initializes PostHog from \`posthog-node\`. With \`enableExceptionAutocapture\`, it captures uncaught exceptions and unhandled promise rejections. Turn it on for the Node.js runtime only: the edge runtime cannot register process listeners, so the client would fail to start there.

                        This looks like this:
                    `}
                </Markdown>
                <CodeBlock
                    blocks={[
                        {
                            language: 'javascript',
                            file: 'lib/posthog-server.js',
                            code: dedent`
                                import { PostHog } from 'posthog-node'

                                let posthogServer = null

                                export function getPostHogServer() {
                                  posthogServer ??= new PostHog(process.env.NEXT_PUBLIC_POSTHOG_PROJECT_TOKEN, {
                                    host: process.env.NEXT_PUBLIC_POSTHOG_HOST,
                                    flushAt: 1,
                                    flushInterval: 0,
                                    // Uncaught exceptions and unhandled promise rejections, on the Node.js runtime only
                                    enableExceptionAutocapture: process.env.NEXT_RUNTIME === 'nodejs',
                                  })
                                  return posthogServer
                                }
                            `,
                        },
                    ]}
                />
                <Markdown>
                    {dedent`
                        You can now use the \`getPostHogServer\` function to capture exceptions your server-side code handles itself. Pass the user's distinct ID when you know it:
                    `}
                </Markdown>
                <CodeBlock
                    blocks={[
                        {
                            language: 'javascript',
                            file: 'JavaScript',
                            code: dedent`
                                const posthog = getPostHogServer()
                                try {
                                  throw new Error('This is a test exception for error tracking')
                                } catch (error) {
                                  posthog.captureException(error, {
                                    distinctId: 'user_distinct_id',
                                    properties: { source: 'test' },
                                  })
                                }
                            `,
                        },
                    ]}
                />
            </>
        ),
    }

    const verifyServerStep: StepDefinition = {
        title: 'Verify server-side exceptions',
        badge: 'recommended',
        checkpoint: true,
        content: (
            <Markdown>
                {dedent`
                    You should also see events and exceptions in PostHog coming from your server-side code in the activity feed.

                    [Check for server events in PostHog](https://app.posthog.com/activity/events)
                `}
            </Markdown>
        ),
    }

    const captureServerExceptionsStep: StepDefinition = {
        title: 'Capturing server-side exceptions',
        badge: 'required',
        content: (
            <>
                <Markdown>
                    {dedent`
                        To capture errors that occur in your server-side code, set up an [\`instrumentation.ts\`](https://nextjs.org/docs/app/building-your-application/optimizing/instrumentation) file at the root of your project (or in \`src/\`). Next.js calls its \`onRequestError\` hook when a Server Component, Route Handler, or Server Action throws. [\`createOnRequestError\`](https://posthog.com/docs/libraries/next-js#capture-server-side-request-errors) returns that hook, and links each error to the user and session. \`register()\` starts the \`posthog-node\` client when the server starts.

                        This looks like this:
                    `}
                </Markdown>
                <CodeBlock
                    blocks={[
                        {
                            language: 'javascript',
                            file: 'instrumentation.js',
                            code: dedent`
                                import { createOnRequestError } from '@posthog/next'
                                import { getPostHogServer } from './lib/posthog-server'

                                export function register() {
                                  if (process.env.NEXT_RUNTIME === 'nodejs') {
                                    getPostHogServer()
                                  }
                                }

                                export const onRequestError = createOnRequestError({
                                  projectToken: process.env.NEXT_PUBLIC_POSTHOG_PROJECT_TOKEN,
                                  host: process.env.NEXT_PUBLIC_POSTHOG_HOST,
                                })
                            `,
                        },
                    ]}
                />
                <Markdown>
                    {dedent`
                        \`onRequestError\` misses errors thrown in \`proxy.ts\` and in Node.js middleware. If your app has either, update your \`proxy.ts\` (or \`middleware.ts\` on Next.js 15 and earlier) to wrap your handler with \`withPostHogProxy\`:
                    `}
                </Markdown>
                <CodeBlock
                    blocks={[
                        {
                            language: 'typescript',
                            file: 'proxy.ts',
                            code: dedent`
                                import { postHogMiddleware, withPostHogProxy } from '@posthog/next'

                                export default withPostHogProxy(postHogMiddleware({ proxy: true }))

                                export const config = {
                                    matcher: ['/((?!_next/static|_next/image|favicon.ico).*)'],
                                }
                            `,
                        },
                    ]}
                />
                <Markdown>
                    {dedent`
                        Errors thrown in \`after()\` callbacks do not reach \`onRequestError\` either. If your app imports \`after\` from \`next/server\`, capture inside each callback:
                    `}
                </Markdown>
                <CodeBlock
                    blocks={[
                        {
                            language: 'typescript',
                            file: 'app/api/orders/route.ts',
                            code: dedent`
                                import { after } from 'next/server'
                                import { getPostHogServer } from '@/lib/posthog-server'

                                after(async () => {
                                  try {
                                    await sendReceipt(order)
                                  } catch (error) {
                                    await getPostHogServer().captureExceptionImmediate(error)
                                    throw error
                                  }
                                })
                            `,
                        },
                    ]}
                />
                <Markdown>
                    {dedent`
                        **Next.js 14 and earlier** run \`instrumentation.js\` only with the \`instrumentationHook\` flag. They never call \`onRequestError\`, so leave it out, and upgrade to capture Server Component, Route Handler and Server Action errors:
                    `}
                </Markdown>
                <CodeBlock
                    blocks={[
                        {
                            language: 'javascript',
                            file: 'next.config.js',
                            code: dedent`
                                module.exports = {
                                  // Only on Next.js 14 and earlier: later versions run instrumentation.js without it
                                  experimental: { instrumentationHook: true },
                                }
                            `,
                        },
                    ]}
                />
                <Markdown>
                    {dedent`
                        You can find a full example of both this and client-side error tracking in our [Next.js error monitoring tutorial](https://posthog.com/tutorials/nextjs-error-monitoring).
                    `}
                </Markdown>
            </>
        ),
    }

    return [
        ...clientSteps,
        captureClientExceptionsStep,
        verifyClientStep,
        installServerStep,
        verifyServerStep,
        captureServerExceptionsStep,
    ]
}

export const NextJSInstallation = createInstallation(getNextJSSteps)
