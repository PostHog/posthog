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
                                    Also add the capture to a [Global Error component](https://nextjs.org/docs/app/building-your-application/routing/error-handling#handling-global-errors) at \`app/global-error.tsx\`, and create one if your app has none: it catches errors in the root layout before \`PostHogProvider\` mounts. Because \`PostHogProvider\` is not mounted when \`global-error.tsx\` renders, use \`captureGlobalError\` from \`@posthog/next\`. If you pass custom \`clientOptions\` to \`PostHogProvider\` (such as \`api_host: '/ingest'\` for a reverse proxy or \`opt_out_capturing_by_default: true\` for consent gating), pass the same \`clientOptions\` as the second argument (for example, \`captureGlobalError(error, { clientOptions: { api_host: '/ingest' } })\`):
                                `}
                            </Markdown>
                            <CodeBlock
                                blocks={[
                                    {
                                        language: 'typescript',
                                        file: 'app/global-error.tsx',
                                        code: dedent`
                                            'use client'
                                            import { captureGlobalError } from '@posthog/next'
                                            import NextError from 'next/error'
                                            import { useEffect } from 'react'

                                            export default function GlobalError({
                                              error,
                                            }: {
                                              error: Error & { digest?: string }
                                            }) {
                                              useEffect(() => {
                                                captureGlobalError(error)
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
                                    For Pages Router, wrap your app with \`PostHogErrorBoundary\` from \`@posthog/next/pages\` inside \`PostHogProvider\` in \`pages/_app.tsx\`. It captures React render errors with PostHog and renders your \`fallback\` UI (passing \`key={router.asPath}\` clears the fallback across route navigations):
                                `}
                            </Markdown>
                            <CodeBlock
                                blocks={[
                                    {
                                        language: 'typescript',
                                        file: 'pages/_app.tsx',
                                        code: dedent`
                                            import type { AppProps } from 'next/app'
                                            import { PostHogProvider, PostHogPageView, PostHogErrorBoundary } from '@posthog/next/pages'

                                            export default function App({ Component, pageProps, router }: AppProps) {
                                              return (
                                                <PostHogProvider
                                                  projectToken={process.env.NEXT_PUBLIC_POSTHOG_PROJECT_TOKEN!}
                                                  clientOptions={{
                                                    api_host: process.env.NEXT_PUBLIC_POSTHOG_HOST,
                                                    defaults: '${SDK_DEFAULTS_DATE}',
                                                  }}
                                                >
                                                  <PostHogPageView />
                                                  <PostHogErrorBoundary
                                                    key={router.asPath}
                                                    fallback={<h2>Something went wrong.</h2>}
                                                  >
                                                    <Component {...pageProps} />
                                                  </PostHogErrorBoundary>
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

    const captureServerExceptionsStep: StepDefinition = {
        title: 'Capturing server-side exceptions',
        badge: 'required',
        content: (
            <>
                <Markdown>
                    {dedent`
                        To capture errors on the server, create an [\`instrumentation.ts\`](https://nextjs.org/docs/app/building-your-application/optimizing/instrumentation) file at the root of your project (or in \`src/\`) and re-export \`register\` and \`onRequestError\` from \`@posthog/next\`. \`register\` initializes the shared server client at startup with process-level exception autocapture (\`enableExceptionAutocapture: true\`) for uncaught exceptions and unhandled promise rejections on the Node.js runtime, and is a safe no-op on Edge. \`onRequestError\` captures errors thrown in Server Components, Route Handlers, and Server Actions, and links each error to the user and session:
                    `}
                </Markdown>
                <CodeBlock
                    blocks={[
                        {
                            language: 'typescript',
                            file: 'instrumentation.ts',
                            code: dedent`
                                export { register, onRequestError } from '@posthog/next'
                            `,
                        },
                    ]}
                />
                <Markdown>
                    {dedent`
                        If you need custom options (such as a custom \`host\`, shared \`serverOptions\`, or a \`beforeCapture\` hook), use \`createRegister\` and \`createOnRequestError\` instead. Because \`register\` is Node.js-only and a safe no-op on Edge, pass any needed \`serverOptions\` to Edge \`createOnRequestError\` or \`withPostHogProxy\` handlers directly:
                    `}
                </Markdown>
                <CodeBlock
                    blocks={[
                        {
                            language: 'typescript',
                            file: 'instrumentation.ts',
                            code: dedent`
                                import { createRegister, createOnRequestError } from '@posthog/next'

                                export const register = createRegister({
                                  serverOptions: { privacyMode: true },
                                })

                                export const onRequestError = createOnRequestError({
                                  beforeCapture: () => ({ service: 'web' }),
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
                        Errors thrown in \`after()\` callbacks do not reach \`onRequestError\` either. If your app imports \`after\` from \`next/server\`, get the request-scoped client with \`getPostHog()\` before calling \`after()\` and capture inside the callback with \`captureExceptionImmediate\`. You can also call \`posthog.captureException(error)\` on the same client to capture handled server errors manually (or use \`createPostHog\` from \`@posthog/next/pages\` in Pages Router):
                    `}
                </Markdown>
                <CodeBlock
                    blocks={[
                        {
                            language: 'typescript',
                            file: 'app/api/orders/route.ts',
                            code: dedent`
                                import { after } from 'next/server'
                                import { createPostHog } from '@posthog/next'

                                const { getPostHog } = createPostHog()

                                export async function POST() {
                                  const posthog = await getPostHog()

                                  after(async () => {
                                    try {
                                      await sendReceipt()
                                    } catch (error) {
                                      await posthog.captureExceptionImmediate(error)
                                      throw error
                                    }
                                  })

                                  return Response.json({ ok: true })
                                }
                            `,
                        },
                    ]}
                />
                <Markdown>
                    {dedent`
                        **Next.js 14 and earlier** run \`instrumentation.ts\` only with the \`instrumentationHook\` flag. They never call \`onRequestError\`, so leave it out, and upgrade to capture Server Component, Route Handler, and Server Action errors:
                    `}
                </Markdown>
                <CodeBlock
                    blocks={[
                        {
                            language: 'javascript',
                            file: 'next.config.js',
                            code: dedent`
                                module.exports = {
                                  // Only on Next.js 14 and earlier: later versions run instrumentation.ts without it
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

    return [
        ...clientSteps,
        captureClientExceptionsStep,
        verifyClientStep,
        captureServerExceptionsStep,
        verifyServerStep,
    ]
}

export const NextJSInstallation = createInstallation(getNextJSSteps)
